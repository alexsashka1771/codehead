import json
from dataclasses import replace
from decimal import Decimal
from http.client import HTTPResponse
from io import BytesIO
from urllib.error import HTTPError

import pytest

from codehead.clinic.files import ROLE_PATHS, text_hash
from codehead.delivery.package import document_hash
from codehead.llm.delivery_provider import validate_output as validate_delivery_output
from codehead.llm.openai_provider import OpenAIProvider, TokenPricing
from codehead.llm.provider import ProviderFailure, ProviderRequest

KEY = "fixture-provider-credential"
RATES = TokenPricing("fixture-rates-v1", Decimal("2"), Decimal("1"), Decimal("8"))


def request():
    return ProviderRequest(
        "product_manager",
        "Clinic",
        f"Plan the appointments application. Authorization: Bearer {KEY}",
        1,
        (),
        max_output_tokens=400,
    )


def response(status="completed", *, reason=None, text=None):
    if text is None:
        text = json.dumps(
            {
                "summary": "Requirements drafted.",
                "artifacts": [{"artifact_type": "requirements", "content": "R01 has a test."}],
                "files": [],
            }
        )
    return {
        "id": "resp_fixture",
        "status": status,
        "incomplete_details": {"reason": reason} if reason else None,
        "output": [
            {"type": "reasoning", "summary": [{"text": "internal, not an artifact"}]},
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text}],
            },
        ],
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "input_tokens_details": {"cached_tokens": 10},
        },
    }


def provider(payload, *, captured=None):
    def open_response(http_request, *, timeout):
        if captured is not None:
            captured.update(
                url=http_request.full_url,
                method=http_request.get_method(),
                headers=dict(http_request.header_items()),
                body=json.loads(http_request.data),
                timeout=timeout,
            )
        result = BytesIO(json.dumps(payload).encode("utf-8"))
        result.headers = {"x-request-id": "req_fixture"}
        return result

    return OpenAIProvider("fixture-model", KEY, RATES, open_response=open_response)


def test_live_provider_sends_the_prepared_json_request_and_uses_measured_tokens():
    captured = {}
    live = provider(response(), captured=captured)
    result = live.run(request())

    assert captured["url"] == "https://api.openai.com/v1/responses"
    assert captured["method"] == "POST"
    assert captured["headers"]["Authorization"] == f"Bearer {KEY}"
    assert 0 < captured["timeout"] <= 120
    assert captured["body"] == {
        "model": "fixture-model",
        "input": live.prepare(request()),
        "max_output_tokens": 400,
        "store": False,
        "truncation": "disabled",
        "service_tier": "default",
        "text": {"format": {"type": "json_object"}},
    }
    assert KEY not in captured["body"]["input"]
    assert result.artifacts[0].content == "R01 has a test."
    assert "internal, not an artifact" not in result.raw_response
    assert result.stop_reason == "stop"
    assert result.request_id == "req_fixture"
    assert (result.input_tokens, result.cached_tokens, result.output_tokens) == (100, 10, 20)
    assert result.cost_usd == 0.00035


def test_incomplete_json_cannot_become_an_artifact_and_keeps_spend():
    live = provider(response("incomplete", reason="max_output_tokens"))
    with pytest.raises(ProviderFailure) as raised:
        live.run(request())

    failure = raised.value
    assert failure.code == "incomplete_provider_output"
    assert failure.dispatched and not failure.uncertain
    assert failure.stop_reason == "max_output_tokens"
    assert failure.request_id == "req_fixture"
    assert failure.usage.output_tokens == 20
    assert failure.usage.cost_usd == 0.00035


def test_invalid_completed_output_preserves_redacted_trace_and_spend():
    live = provider(response(text=f"Invalid JSON containing {KEY}"))
    with pytest.raises(ProviderFailure) as raised:
        live.run(request())

    failure = raised.value
    assert failure.code == "invalid_provider_output"
    assert KEY not in failure.raw_response
    assert "[REDACTED:secret]" in failure.raw_response
    assert failure.usage.input_tokens == 100


@pytest.mark.parametrize(
    ("status", "code", "uncertain"),
    [
        (401, "provider_credentials", False),
        (429, "provider_rate_limited", False),
        (500, "provider_outcome_unknown", True),
    ],
)
def test_http_failures_do_not_store_the_response_body_or_invent_usage(status, code, uncertain):
    def open_response(http_request, *, timeout):
        raise HTTPError(
            http_request.full_url,
            status,
            KEY,
            {"x-request-id": "req_rejected"},
            BytesIO(KEY.encode("utf-8")),
        )

    live = OpenAIProvider("fixture-model", KEY, RATES, open_response=open_response)
    with pytest.raises(ProviderFailure) as raised:
        live.run(request())

    failure = raised.value
    assert (failure.code, failure.uncertain, failure.dispatched) == (code, uncertain, True)
    assert failure.request_id == "req_rejected"
    assert failure.usage is None and failure.raw_response is None
    assert KEY not in str(failure)


def test_timeout_after_dispatch_is_not_retried_or_counted_as_free():
    calls = []

    def open_response(http_request, *, timeout):
        calls.append(http_request)
        raise TimeoutError(KEY)

    live = OpenAIProvider("fixture-model", KEY, RATES, open_response=open_response)
    with pytest.raises(ProviderFailure) as raised:
        live.run(request())

    failure = raised.value
    assert failure.uncertain and failure.dispatched and failure.usage is None
    assert len(calls) == 1
    assert KEY not in str(failure)


def test_elapsed_deadline_before_transport_never_dispatches(monkeypatch):
    clock = iter((0.0, 121.0))
    monkeypatch.setattr("codehead.llm.openai_provider.monotonic", lambda: next(clock))

    def open_response(*_args, **_options):
        pytest.fail("The budget expired before dispatch")

    live = OpenAIProvider("fixture-model", KEY, RATES, open_response=open_response)
    with pytest.raises(ProviderFailure) as raised:
        live.run(request())

    assert raised.value.code == "budget_exceeded"
    assert not raised.value.dispatched


def test_http_body_must_reach_content_length_even_when_the_json_prefix_is_complete():
    content = json.dumps(response()).encode("utf-8")
    wire = (
        f"HTTP/1.1 200 OK\r\nContent-Length: {len(content) + 40}\r\nX-Request-ID: req_short\r\n\r\n"
    ).encode("ascii") + content

    class Socket:
        def makefile(self, mode):
            return BytesIO(wire)

    http_response = HTTPResponse(Socket())
    http_response.begin()
    live = OpenAIProvider("fixture-model", KEY, RATES, open_response=lambda *a, **k: http_response)
    with pytest.raises(ProviderFailure) as raised:
        live.run(request())

    assert raised.value.code == "provider_outcome_unknown"
    assert raised.value.uncertain and raised.value.dispatched
    assert raised.value.request_id == "req_short" and raised.value.raw_response is None


def test_incomplete_assistant_message_cannot_be_applied_even_if_the_envelope_is_completed():
    payload = response()
    payload["output"][1]["status"] = "incomplete"
    with pytest.raises(ProviderFailure) as raised:
        provider(payload).run(request())

    assert raised.value.code == "incomplete_provider_output"
    assert raised.value.usage.output_tokens == 20


def test_invalid_nesting_omits_raw_trace_but_preserves_reported_usage():
    payload = response(text="[" * 1400 + "0" + "]" * 1400)
    with pytest.raises(ProviderFailure) as raised:
        provider(payload).run(request())

    assert raised.value.code == "invalid_provider_output"
    assert raised.value.raw_response is None
    assert raised.value.usage.cost_usd == 0.00035


@pytest.mark.parametrize("field", ["summary", "artifact", "raw"])
def test_nul_in_provider_text_never_reaches_a_persisted_text_field(field):
    result = {
        "summary": "Requirements drafted.",
        "artifacts": [{"artifact_type": "requirements", "content": "Requirement checked."}],
        "files": [],
    }
    if field == "summary":
        result["summary"] += chr(0)
    elif field == "artifact":
        result["artifacts"][0]["content"] += chr(0)
    text = json.dumps(result)
    if field == "raw":
        text += chr(0)
    with pytest.raises(ProviderFailure) as raised:
        provider(response(text=text)).run(request())

    failure = raised.value
    assert failure.code == "invalid_provider_output"
    assert failure.raw_response is None or chr(0) not in failure.raw_response
    assert failure.usage.cost_usd == 0.00035


@pytest.mark.parametrize(
    ("role", "role_details"),
    [
        ("product_manager", ("requirements", "REQ-008", "scenarios")),
        ("architect", ("architecture", "api_contract", "database_schema")),
        ("cto", ("decision", "risks", "budget")),
        ("backend", ("create_app", "fixed_now", "partial UNIQUE indexes")),
        ("frontend", ("default export", "Asia/Yekaterinburg", "409")),
    ],
)
def test_live_prompt_names_role_outputs_and_pinned_context(role, role_details):
    profile = {
        "definition": {"id": "clinic_demo/v1", "timezone": "Asia/Yekaterinburg"},
        "schemas": {"health": {"type": "object"}},
        "template_files": [{"relative_path": "backend/main.py", "content": "trusted entrypoint"}],
    }
    files = tuple(
        {"relative_path": path, "base_hash": "b" * 64, "artifact_id": "source", "version": 2}
        for path in sorted(ROLE_PATHS.get(role, ()))
    )
    live = provider(response())
    prompt = live.prepare(
        replace(request(), role=role, profile_context=profile, candidate_files=files)
    )
    instructions, context = prompt.split("\n\nPinned context (JSON):\n")
    assert all(detail in instructions for detail in role_details)
    context = json.loads(context)
    assert context["profile"] == profile
    assert context["role"] == role
    if files:
        assert context["candidate_files"] == list(files)
        assert "base_hash" in instructions and "exactly three" in instructions


def quality_pins():
    return {
        "run_id": "run",
        "task_id": "qa",
        "candidate_id": "candidate",
        "revision": 1,
        "tree_hash": "a" * 64,
        "manifest_artifact_id": "manifest",
        "manifest_hash": text_hash("{}"),
        "profile_version": "clinic_demo/v1",
        "profile_hash": "b" * 64,
        "acceptance_suite_hash": "c" * 64,
        "template_hash": "d" * 64,
    }


@pytest.mark.parametrize("outcome", ["passed", "failed"])
def test_live_qa_uses_trusted_outcomes_and_typed_evidence(outcome):
    pins = quality_pins()
    tree = "e" * 64
    tools = [
        {
            "id": operation,
            "operation_id": operation,
            "status": "succeeded",
            "exit_code": 0,
            "error_code": None,
            "report": None,
        }
        for operation in ("validate_backend", "test_backend", "build_frontend")
    ]
    if outcome == "failed":
        tools[1].update(status="failed", exit_code=1, error_code="tool_failed")
    tools[1]["report"] = {
        "status": outcome,
        "exit_code": tools[1]["exit_code"],
        "profile_hash": pins["profile_hash"],
        "profile_hash_after": pins["profile_hash"],
        "suite_hash": pins["acceptance_suite_hash"],
        "suite_hash_after": pins["acceptance_suite_hash"],
        "candidate_hash": tree,
        "candidate_hash_after": tree,
        "isolation_level": "process_only",
    }
    quality = {
        "pins": pins,
        "cycle_id": "cycle",
        "iteration": 1,
        "prior_bug_ids": ["bug-prior"],
        "execution_tree_hash": tree,
        "tools": tools,
    }
    qa = replace(request(), role="qa", quality_context=quality)
    prompt = provider(response()).prepare(qa)
    instructions, context = prompt.split("\n\nPinned context (JSON):\n")
    context = json.loads(context)
    assert {"test_report", "bug"} == context["quality_schemas"].keys()
    assert context["quality"] == quality
    assert context["verified_quality_status"] == outcome
    assert "resolves_bug_ids" in instructions and "proposed_tests" in instructions


def test_live_qa_rejects_invalid_evidence_before_dispatch():
    captured = {}
    qa = replace(request(), role="qa", quality_context={"tools": []})
    with pytest.raises(ProviderFailure) as raised:
        provider(response(), captured=captured).run(qa)
    assert raised.value.code == "invalid_quality_evidence"
    assert not raised.value.dispatched and not captured


def delivery_request():
    pins = quality_pins()
    build = {"status": "passed"}
    qa_content = json.dumps(
        {
            **pins,
            "cycle_id": "cycle",
            "iteration": 0,
            "status": "passed",
            "tool_run_ids": ["build"],
            "requirements": [],
            "proposed_tests": [],
        }
    )
    runner_content = json.dumps(
        {
            "operation_id": "build_frontend",
            "status": "succeeded",
            "exit_code": 0,
            "cycle_id": "cycle",
            "tool_run_id": "build",
            "build_report_hash": document_hash(build),
        }
    )
    smoke_content = json.dumps(
        {
            "tool_run_id": "smoke",
            "package_id": "package",
            "package_generation": 1,
            "status": "succeeded",
            "report": {
                "status": "passed",
                "package_tree_hash": "e" * 64,
                "health_status": 200,
                "index_status": 200,
                "fresh_database": True,
                "owned_processes_stopped": True,
            },
        }
    )
    package = {
        **pins,
        "task_id": "devops",
        "source": "live",
        "package_id": "package",
        "package_generation": 1,
        "package_manifest_hash": "f" * 64,
        "package_manifest_byte_size": 100,
        "package_tree_hash": "e" * 64,
        "package_archive_hash": "0" * 64,
        "package_archive_byte_size": 300,
        "package_payload_byte_size": 100,
        "package_file_count": 3,
        "qa_cycle_id": "cycle",
        "qa_report_artifact_id": "qa-report",
        "qa_report_hash": text_hash(qa_content),
        "build_tool_run_id": "build",
        "build_report_artifact_id": "build-report",
        "build_report_hash": document_hash(build),
        "smoke_tool_run_id": "smoke",
        "smoke_report_artifact_id": "smoke-report",
        "smoke_report_hash": text_hash(smoke_content),
    }
    inputs = tuple(
        {
            "id": artifact,
            "artifact_type": kind,
            "content": content,
            "content_hash": text_hash(content),
        }
        for artifact, kind, content in (
            ("manifest", "candidate_manifest", "{}"),
            ("qa-report", "test_report", qa_content),
            ("build-report", "tool_report", runner_content),
            ("smoke-report", "smoke_report", smoke_content),
        )
    )
    return replace(
        request(),
        role="devops",
        inputs=inputs,
        delivery_context={"package": package, "build_report": build},
    )


def delivery_response(package, runbook):
    return response(
        text=json.dumps(
            {
                "summary": "The package can be opened from its local preview controls.",
                "artifacts": [
                    {
                        "artifact_type": "deployment_package",
                        "media_type": "application/json",
                        "content": json.dumps(package),
                    },
                    {"artifact_type": "runbook", "media_type": "text/markdown", "content": runbook},
                ],
                "files": [],
            }
        )
    )


def test_live_devops_accepts_its_own_runbook_for_the_pinned_package():
    devops = delivery_request()
    package = devops.delivery_context["package"]
    runbook = (
        "# Verify the local package\n\n"
        f"Check ZIP SHA-256 `{package['package_archive_hash']}` for `{package['package_id']}`. "
        "Inspect `qa-report`, `build-report` and `smoke-report`, then open and stop preview."
    )
    live = provider(delivery_response(package, runbook))
    prompt = live.prepare(devops)
    instructions, context = prompt.split("\n\nPinned context (JSON):\n")
    assert all(word in instructions for word in ("deployment_package", "runbook", "process_only"))
    assert json.loads(context)["delivery"]["package"]["source"] == "live"
    result = live.run(devops)
    validate_delivery_output(devops, result)
    assert result.artifacts[1].content == runbook


@pytest.mark.parametrize(
    ("changed", "runbook"),
    [
        ({"source": "test"}, "# Preview instructions"),
        ({"package_archive_hash": "1" * 64}, "# Preview instructions"),
        ({"qa_report_artifact_id": " qa-report "}, "# Preview instructions"),
        ({"package_generation": True}, "# Preview instructions"),
        ({}, " \n"),
    ],
)
def test_live_devops_rejects_a_changed_package_or_blank_runbook(changed, runbook):
    devops = delivery_request()
    package = devops.delivery_context["package"] | changed
    result = provider(delivery_response(package, runbook)).run(devops)
    with pytest.raises(ProviderFailure) as raised:
        validate_delivery_output(devops, result)
    assert raised.value.code == "invalid_provider_output"
