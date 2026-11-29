import json
from dataclasses import asdict, replace
from datetime import timedelta
from io import BytesIO

import pytest
from conftest import command_headers
from fastapi.testclient import TestClient
from test_delivery_workflow import BuildRunner, ObservedRuntime
from test_live_budget import live_settings
from test_live_provider import provider, response

from codehead.contracts import DecisionResolution, StartRun, ToolCommand
from codehead.delivery.package import PackageCompiler
from codehead.errors import DomainError
from codehead.llm.live_config import configure_live
from codehead.llm.openai_provider import OpenAIProvider
from codehead.llm.provider import ArtifactDraft
from codehead.llm.test_provider import TestProvider
from codehead.main import create_app
from codehead.runner.execution import ExecutionResult
from codehead.workflow.worker import Worker
from codehead.workflow.worker_service import WorkerService

pytestmark = pytest.mark.integration


@pytest.fixture
def configured(database):
    token = "fixture-live-command-token"
    settings = live_settings(
        allowed_hosts=("testserver",),
        command_token=token,
        llm_max_cost_usd="0.10",
        llm_max_tokens="30000",
    )
    config, _ = configure_live(settings)
    captured = {}
    actual_adapter = provider(response(), captured=captured)
    worker_service = WorkerService(database, live_config=config, live_provider=actual_adapter)
    with TestClient(
        create_app(settings=settings, database=database), headers={"X-CodeHead-Token": token}
    ) as client:
        project = client.post(
            "/api/projects",
            headers=command_headers(),
            json={"name": "Appointments", "description": "Manage an appointments schedule."},
        )
        assert project.status_code == 201
        yield client, worker_service, project.json()["id"], config, captured


def test_live_start_requires_a_matching_worker_and_records_provider_evidence(configured):
    client, service, project_id, config, captured = configured
    starts = f"/api/projects/{project_id}/runs"
    offer_id = config.offer.configuration_id
    body = {"mode": "live", "live_profile": offer_id}
    assert client.get("/api/capabilities").json()["live_start"] is None
    unavailable = client.post(starts, headers=command_headers(), json=body)
    assert unavailable.status_code == 503
    service.register("live-worker")

    capability = client.get("/api/capabilities").json()
    assert capability["live_start"]["configuration_id"] == offer_id
    assert capability["live_start"]["limits"]["max_cost_usd"] == 0.10
    assert (
        next(item for item in capability["capabilities"] if item["id"] == "live_generation")[
            "status"
        ]
        == "available"
    )
    stale = client.post(starts, headers=command_headers(), json={**body, "live_profile": "0" * 64})
    assert stale.status_code == 409
    started = client.post(starts, headers=command_headers(), json=body)
    assert started.status_code == 201, started.json()
    assert started.json()["live_profile"] == offer_id
    assert started.json()["limits"]["max_tokens"] == 30000
    assert not captured
    run = started.json()["id"]

    assert Worker(service, owner="live-worker").run_once(), service.snapshot(run).run.blocked_reason
    saved = client.get(f"/api/runs/{run}/snapshot").json()
    assert saved["usage"]["request_count"] == 1
    assert saved["usage"]["cached_tokens"] == 10
    assert saved["usage"]["source"] == "live"
    assert saved["usage"]["cost_usd"] == 0.00035
    (requirements,) = saved["artifacts"]
    assert requirements["provenance"]["origin"] == "llm"
    (attempt,) = saved["agent_runs"]
    assert attempt["provider"] == "openai"
    assert attempt["provider_request_id"] == "req_fixture"
    assert attempt["parameters"]["price_version"] == "fixture-rates-v1"
    assert attempt["parameters"]["reservation"]["output_tokens"] >= 20
    assert captured["body"]["model"] == "fixture-model"


def test_saved_runs_without_live_opt_in_never_dispatch_when_live_is_configured(configured):
    client, service, project_id, _, captured = configured
    result = client.post(
        f"/api/projects/{project_id}/runs", headers=command_headers(), json={"mode": "live"}
    )
    assert result.status_code == 201
    Worker(service, owner="live-worker").run_once()
    saved = client.get(f"/api/runs/{result.json()['id']}/snapshot").json()
    assert saved["run"]["status"] == "blocked"
    assert saved["agent_runs"] == []
    assert saved["usage"]["cost_usd"] is None
    assert not captured


def test_live_blocks_an_unaffordable_request_before_provider_dispatch(configured):
    client, service, project_id, config, captured = configured
    service.register("live-worker")
    started = client.post(
        f"/api/projects/{project_id}/runs",
        headers=command_headers(),
        json={
            "mode": "live",
            "live_profile": config.offer.configuration_id,
            "limits": {"max_cost_usd": 0.000001},
        },
    )
    assert started.status_code == 201
    Worker(service, owner="live-worker").run_once()
    saved = service.snapshot(started.json()["id"])
    assert saved.run.status == "blocked"
    assert "бюджет" in saved.run.blocked_reason
    assert saved.agent_runs == [] and not captured


def test_incomplete_live_response_that_exceeds_reservation_cannot_retry(configured):
    client, service, project_id, config, _ = configured
    owner = "live-worker"
    service.register(owner)
    started = client.post(
        f"/api/projects/{project_id}/runs",
        headers=command_headers(),
        json={"mode": "live", "live_profile": config.offer.configuration_id},
    )
    assert started.status_code == 201
    payload = response("incomplete", reason="max_output_tokens")
    payload["usage"]["output_tokens"] = 4096
    capture = {}
    service.live_provider = provider(payload, captured=capture)
    worker = Worker(service, owner=owner)
    assert worker.run_once()
    saved = service.snapshot(started.json()["id"])
    assert capture
    assert saved.run.status == "blocked" and saved.artifacts == []
    (attempt,) = saved.agent_runs
    assert attempt.error_code == "budget_exceeded"
    assert saved.usage.output_tokens == 4096
    assert saved.usage.cost_usd == 0.032958
    assert not worker.run_once()


def test_live_retries_invalid_format_once_and_accounts_for_both_calls(configured):
    client, service, project_id, config, _ = configured
    owner = "live-worker"
    service.register(owner)
    result = client.post(
        f"/api/projects/{project_id}/runs",
        headers=command_headers(),
        json={"mode": "live", "live_profile": config.offer.configuration_id},
    )
    assert result.status_code == 201
    run_id = result.json()["id"]
    prompts = []
    payloads = iter(
        (
            response("incomplete", reason="max_output_tokens"),
            response(text="Malformed response"),
        )
    )

    def open_response(request, *, timeout):
        prompts.append(json.loads(request.data)["input"])
        reply = BytesIO(json.dumps(next(payloads)).encode("utf-8"))
        reply.headers = {}
        return reply

    service.live_provider._open = open_response
    worker = Worker(service, owner=owner)
    assert worker.run_once()
    first = service.snapshot(run_id)
    assert first.run.status == "running"
    assert first.agent_runs[0].status == "failed"
    assert first.artifacts == []
    assert first.usage.cost_usd == 0.00035
    assert worker.run_once()
    final = service.snapshot(run_id)
    assert final.run.status == "blocked"
    assert final.usage.request_count == 2
    assert final.usage.cost_usd == 0.0007
    assert final.agent_runs[1].retry_of_attempt_id == final.agent_runs[0].id
    assert final.artifacts == []
    assert len(prompts) == 2 and "max_output_tokens" in prompts[1]
    assert not worker.run_once()


def test_live_retries_an_uncertain_dispatch_only_after_approval_with_retained_reserve(configured):
    client, service, project_id, config, captured = configured
    owner = "live-worker"
    service.register(owner)
    started = client.post(
        f"/api/projects/{project_id}/runs",
        headers=command_headers(),
        json={"mode": "live", "live_profile": config.offer.configuration_id},
    )
    assert started.status_code == 201
    run_id = started.json()["id"]

    def timeout(*_args, **_options):
        raise TimeoutError

    adapter = service.live_provider
    normal_open = adapter._open
    adapter._open = timeout
    worker = Worker(service, owner=owner)
    assert worker.run_once()
    failed = service.snapshot(run_id)
    (attempt,) = failed.agent_runs
    assert attempt.status == "uncertain"
    assert not worker.run_once()
    adapter._open = normal_open
    (decision,) = failed.decisions
    service.resolve_decision(
        decision.id,
        DecisionResolution(
            version=decision.version, choice="retry_with_risk", comment="Accept duplicate risk."
        ),
        decision.id,
        "test-live-risk",
    )

    assert worker.run_once(), service.snapshot(run_id).run.blocked_reason
    after = service.snapshot(run_id)
    assert captured and after.agent_runs[1].status == "succeeded"
    assert after.agent_runs[1].retry_of_attempt_id == attempt.id
    assert after.agent_runs[0].status == "uncertain" and after.usage.cost_usd is None


def assert_manual_tool_deadline(service, worker, run, command, monkeypatch):
    expired = run.created_at + timedelta(seconds=run.limits.max_duration_seconds)
    near_deadline = expired - timedelta(seconds=6, milliseconds=500)

    queued = service.queue_tool(run.id, command, "before-claim", "test")
    with monkeypatch.context() as clock:
        clock.setattr(service, "clock", lambda: expired)
        with pytest.raises(DomainError) as late:
            service.queue_tool(run.id, command, "after-expiry", "test")
        assert late.value.code == "run_duration_exceeded"
        assert service.claim_tool(worker.owner) is None
    (cancelled,) = service.tool_runs(run.id)
    assert cancelled.id == queued.id and cancelled.status == "cancelled"
    assert cancelled.error_code == "run_duration_exceeded"

    service.queue_tool(run.id, command, "before-begin", "test")
    with monkeypatch.context() as clock:
        clock.setattr(service, "clock", lambda: near_deadline)
        lease = service.claim_tool(worker.owner)
        assert lease.tool.timeout_seconds == 6
        clock.setattr(service, "clock", lambda: expired)
        assert not service.begin_tool(lease)
    assert (
        next(tool for tool in service.tool_runs(run.id) if tool.id == lease.tool.id).status
        == "cancelled"
    )

    service.queue_tool(run.id, command, "before-finish", "test")
    with monkeypatch.context() as clock:
        clock.setattr(service, "clock", lambda: near_deadline)
        lease = service.claim_tool(worker.owner)
        assert service.begin_tool(lease)
        clock.setattr(service, "clock", lambda: expired)
        assert service.tool_should_stop(lease)
        finished = service.finish_tool(lease, ExecutionResult(status="succeeded", exit_code=0))
    assert finished.status == "timed_out" and finished.error_code == "run_duration_exceeded"


@pytest.mark.parametrize("uncertain_role", [None, "qa", "devops"])
def test_live_candidate_requires_review_and_flows_through_all_seven_roles(
    configured, tmp_path, monkeypatch, uncertain_role
):
    _, base, project_id, _, _ = configured
    settings = live_settings(llm_max_tokens="500000", llm_max_cost_usd="5")
    config, _ = configure_live(settings)
    calls = []

    class FixtureResponses(OpenAIProvider):
        def run(self, request):
            calls.append(request.role)
            if request.role == uncertain_role and calls.count(request.role) == 1:

                def timeout(*_args, **_options):
                    raise TimeoutError

                self._open = timeout
                return super().run(request)
            if request.role == "devops":
                package = request.delivery_context["package"]
                assert package["source"] == "live"
                summary = "Release checks refer to the measured package and smoke."
                artifacts = (
                    ArtifactDraft("deployment_package", json.dumps(package), "application/json"),
                    ArtifactDraft(
                        "runbook",
                        f"Package {package['package_id']}, ZIP {package['package_archive_hash']}. "
                        f"Inspect QA {package['qa_report_artifact_id']} and smoke "
                        f"{package['smoke_tool_run_id']}. Use the local preview controls.",
                    ),
                )
                files = ()
            else:
                if request.role in {"backend", "frontend"}:
                    assert "database_schema" in {item["artifact_type"] for item in request.inputs}
                    request = replace(
                        request,
                        inputs=tuple(
                            item
                            for item in request.inputs
                            if item["artifact_type"] != "database_schema"
                        ),
                    )
                draft = TestProvider(with_files=True).run(request)
                summary, artifacts, files = draft.summary, draft.artifacts, draft.files
                if request.role == "architect":
                    artifacts += (
                        ArtifactDraft("database_schema", "SQLite slot index and transaction."),
                    )
            payload = response(
                text=json.dumps(
                    {
                        "summary": summary,
                        "artifacts": [asdict(item) for item in artifacts],
                        "files": [item.model_dump(mode="json") for item in files],
                    }
                )
            )

            def open_response(*_args, **_options):
                reply = BytesIO(json.dumps(payload).encode("utf-8"))
                reply.headers = {}
                return reply

            self._open = open_response
            return super().run(request)

    adapter = FixtureResponses(
        config.offer.model, settings.llm_api_key.get_secret_value(), config.pricing
    )
    runtime = ObservedRuntime("passed")
    runner_root = tmp_path / "tool-runs"
    service = WorkerService(
        base.database,
        live_config=config,
        live_provider=adapter,
        workspace_root=tmp_path / "candidates",
        tool_runner=BuildRunner(runner_root, 0),
        package_compiler=PackageCompiler(runner_root, tmp_path / "packages"),
        preview_runtime=runtime,
        preview_data_root=tmp_path / "preview",
    )
    worker = Worker(service, owner="live-workflow")
    service.register(worker.owner)
    run = service.start_run(
        project_id,
        StartRun(mode="live", live_profile=config.offer.configuration_id),
        "start-live",
        "test-live",
    )
    approved = []
    manual_check = None
    for _ in range(80):
        current = service.snapshot(run.id)
        if current.run.status == "succeeded":
            break
        pending = next((d for d in current.decisions if d.status == "open"), None)
        if pending:
            if pending.kind == "uncertain_outcome":
                choice = "retry_with_risk" if pending.blocking else "confirm_failed"
                assert current.usage.cost_usd is None
                service.resolve_decision(
                    pending.id,
                    DecisionResolution(
                        version=pending.version, choice=choice, comment="Fixture outcome reviewed."
                    ),
                    pending.id,
                    "test-live-retry",
                )
                if pending.blocking:
                    assert worker.run_once()
                    retried = service.snapshot(run.id)
                    (retry,) = (
                        attempt
                        for attempt in retried.agent_runs
                        if attempt.retry_of_attempt_id == pending.attempt_id
                    )
                    assert retry.status == "succeeded" and retry.decision_id == pending.id
                    assert retried.usage.cost_usd is None
                    assert retried.quality_cycles[0].id == current.quality_cycles[0].id
                    if uncertain_role == "devops":
                        assert (
                            retried.delivery.package_generation
                            == current.delivery.package_generation
                        )
                continue
            if pending.kind == "candidate_execution":
                assert current.candidate.status == "ready"
                assert current.candidate.manifest_artifact_id in pending.artifact_ids
                assert not current.tool_runs
                assert service.claim_tool(worker.owner) is None
                manual_check = ToolCommand(
                    operation_id="validate_backend",
                    workspace_id=current.candidate.id,
                    snapshot_version=current.candidate.revision,
                )
                with pytest.raises(DomainError) as unreviewed:
                    service.queue_tool(run.id, manual_check, "pre-review", "test")
                assert unreviewed.value.code == "candidate_not_reviewed"
            approved.append(pending.kind)
            service.resolve_decision(
                pending.id,
                DecisionResolution(version=pending.version, choice="approve"),
                pending.id,
                "test-live-review",
            )
            if pending.kind == "candidate_execution" and uncertain_role is None:
                assert_manual_tool_deadline(service, worker, run, manual_check, monkeypatch)
        elif current.run.status == "blocked":
            pytest.fail(current.run.blocked_reason)
        worker.run_once()
    else:
        pytest.fail(f"Live workflow did not finish: {current.run.blocked_reason}")

    assert approved == ["architecture_approval", "candidate_execution"]
    roles = ["product_manager", "architect", "cto", "backend", "frontend", "qa", "devops"]
    if uncertain_role:
        roles.insert(roles.index(uncertain_role), uncertain_role)
    assert calls == roles
    assert current.usage.request_count == len(calls) and current.usage.source == "live"
    assert all(attempt.provider == "openai" for attempt in current.agent_runs)
    assert sum(attempt.status == "succeeded" for attempt in current.agent_runs) == 7
    assert {item.origin for item in current.candidate.files} == {"template", "generated"}
    assert current.quality_cycles[0].status == "passed"
    assert current.delivery.status == "ready" and len(runtime.smokes) == 1
    assert service.delivery_archive(run.id, current.delivery.id)[1].startswith(b"PK")
