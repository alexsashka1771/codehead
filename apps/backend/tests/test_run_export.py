import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zipfile import ZipFile

import pytest
from conftest import command_headers
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from test_delivery_workflow import configured_run
from test_quality_workflow import drain

from codehead.llm.test_provider import TestProvider
from codehead.main import create_app
from codehead.persistence import export as run_archive
from codehead.persistence.models import Agent, AgentRun, Artifact, Event, Run, WorkerHeartbeat
from codehead.settings import Settings
from codehead.workflow.worker import Worker
from codehead.workflow.worker_service import WorkerService

pytestmark = pytest.mark.integration


def _start(client, project, *, mode="live"):
    response = client.post(
        f"/api/projects/{project['id']}/runs", json={"mode": mode}, headers=command_headers()
    )
    assert response.status_code == 201
    return response.json()["id"]


def _cancel(client, run_id):
    response = client.post(
        f"/api/runs/{run_id}/commands", json={"command": "cancel"}, headers=command_headers()
    )
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"


def _json_lines(archive, path):
    return [json.loads(line) for line in archive.read(path).splitlines()]


def test_recording_reads_leave_an_expired_worker_for_live_observation(client, project, database):
    historical = _start(client, project)
    _cancel(client, historical)
    current = _start(client, project, mode="test")
    assert Worker(WorkerService(database), owner="recording-worker").run_once()
    with database.sessions.begin() as session:
        heartbeat = session.get(WorkerHeartbeat, "recording-worker")
        heartbeat.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        before = session.get(Run, current).last_event_seq

    for endpoint in ("snapshot", "events"):
        response = client.get(f"/api/runs/{current}/{endpoint}?recording=true")
        assert response.status_code == 409
        assert response.json()["code"] == "recording_unavailable"
        missing = client.get(f"/api/runs/{uuid4()}/{endpoint}?recording=true")
        assert missing.status_code == 404

    path = f"/api/runs/{historical}"
    snapshot = client.get(f"{path}/snapshot?recording=true").json()
    first = client.get(f"{path}/events?recording=true&limit=3").json()
    rest = client.get(f"{path}/events?recording=true&after_seq=3").json()
    assert snapshot["run"]["status"] == "cancelled"
    assert first["has_more"]
    assert first["next_after_seq"] == 3
    assert not rest["has_more"]
    assert rest["next_after_seq"] == snapshot["last_event_seq"]
    assert [event["seq"] for event in first["events"] + rest["events"]] == list(
        range(1, snapshot["last_event_seq"] + 1)
    )
    assert client.get(f"{path}/events?recording=true&limit=201").status_code == 422
    assert client.get(f"{path}/events?recording=invalid").status_code == 422
    assert client.get(f"{path}/events?recording=true&after_seq=100").status_code == 409
    assert client.get(f"{path}/export").status_code == 200

    with database.read() as session:
        assert session.get(Run, current).last_event_seq == before
        assert "idle" in set(
            session.scalars(select(Agent.lifecycle).where(Agent.run_id == current))
        )

    live = client.get(f"/api/runs/{current}/snapshot").json()
    assert live["last_event_seq"] == before + 1
    assert all(agent["lifecycle"] == "offline" for agent in live["agents"])


def test_replay_capability_depends_on_database_and_not_on_worker(client):
    by_name = {item["id"]: item for item in client.get("/api/capabilities").json()["capabilities"]}
    assert by_name["worker"]["status"] == "disabled"
    assert by_name["replay"]["status"] == "available"

    settings = Settings(allowed_hosts=("testserver",), database_url="")
    with TestClient(create_app(settings=settings)) as offline:
        by_name = {
            item["id"]: item for item in offline.get("/api/capabilities").json()["capabilities"]
        }
        assert by_name["replay"]["status"] == "degraded"
        assert by_name["replay"]["reason"]
        unavailable = offline.get(f"/api/runs/{uuid4()}/export")
        assert unavailable.status_code == 503
        assert unavailable.json()["code"] == "dependency_unavailable"


def test_export_contains_only_the_requested_run_and_preserves_recorded_artifacts(
    client, database, project, caplog
):
    command_secret = client.app.state.settings.command_token.get_secret_value()
    database_secret = "synthetic-export-db-canary"
    authorization = "redact-export-authorization-canary"
    cookie = "redact-export-cookie-canary"
    unknown = "redact-export-unknown-version-canary"
    folded = "redact-export-folded-header-canary"
    auth_fixture = f"Authorization: Bearer {authorization}\nCookie: session={cookie}\n"
    client.app.state.settings.database_url = SecretStr(
        f"postgresql+psycopg://fixture:{database_secret}@127.0.0.1/codehead_test"
    )

    class CanaryProvider(TestProvider):
        calls = 0

        def run(self, request):
            self.calls += 1
            result = super().run(request)
            return replace(
                result,
                raw_response=f"{result.raw_response}\n{auth_fixture} sensitive {command_secret}",
            )

    provider = CanaryProvider()
    worker = Worker(
        WorkerService(database, secrets=(command_secret,)),
        owner="redaction-worker",
        provider=provider,
    )
    run_id = _start(client, project, mode="test")
    assert worker.run_once()
    assert worker.run_once()
    _cancel(client, run_id)
    other_id = _start(client, project, mode="test")
    assert worker.run_once()
    before_calls = provider.calls

    with database.sessions.begin() as session:
        attempts = list(
            session.scalars(
                select(AgentRun).where(AgentRun.run_id == run_id).order_by(AgentRun.created_at)
            )
        )
        assert all(
            value not in attempts[0].redacted_response
            for value in (command_secret, authorization, cookie)
        )
        attempts[
            0
        ].redacted_prompt += (
            f"\nlegacy prompt {database_secret}\n{auth_fixture}Authorization:\n Basic {folded}\n"
        )
        attempts[0].parameters = {**attempts[0].parameters, "headers": {"Cookie": cookie}}
        attempts[1].redaction_version = "unrecognized"
        attempts[1].redacted_prompt = unknown
        first_id, second_id = [attempt.id for attempt in attempts]
        other_attempt = session.scalar(select(AgentRun.id).where(AgentRun.run_id == other_id))
        artifact_id = session.scalar(select(Artifact.id).where(Artifact.run_id == run_id))
        # Relative paths are metadata and do not determine archive member names.
        session.get(Artifact, artifact_id).relative_path = "../../unsafe-entry"

    path = f"/api/runs/{run_id}"
    expected = client.get(f"{path}/snapshot?recording=true").json()
    expected_events = client.get(f"{path}/events?recording=true").json()["events"]
    response = client.get(f"{path}/export")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"] == (
        f'attachment; filename="codehead-run-{run_id}.zip"'
    )
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert client.get(f"{path}/export").content == response.content
    assert provider.calls == before_calls

    with ZipFile(io.BytesIO(response.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["format"] == "codehead-run-export"
        assert manifest["schema_version"] == 1
        assert manifest["run_id"] == run_id
        assert manifest["project_id"] == project["id"]
        assert manifest["run_status"] == "cancelled"
        assert manifest["last_event_seq"] == expected["last_event_seq"]
        snapshot = json.loads(archive.read("snapshot.json"))
        assert snapshot["run"] == expected["run"]
        assert snapshot["tasks"] == expected["tasks"]
        assert snapshot["usage"] == expected["usage"]
        assert snapshot["agent_runs"][0]["parameters"]["headers"]["Cookie"] == "[REDACTED:cookies]"
        assert _json_lines(archive, "events.jsonl") == expected_events

        traces = {entry["attempt_id"]: entry for entry in _json_lines(archive, "traces.jsonl")}
        assert set(traces) == {first_id, second_id}
        assert traces[first_id]["status"] == "included"
        trace = traces[first_id]["trace"]
        assert "legacy prompt [REDACTED:secret]" in trace["prompt"]
        assert trace["raw_response"]
        assert trace["stop_reason"] == expected["agent_runs"][0]["stop_reason"]
        assert trace["input_versions"] == expected["agent_runs"][0]["input_versions"]
        assert traces[second_id] == {"attempt_id": second_id, "status": "unverified"}

        recording_trace = client.get(f"/api/agent-runs/{first_id}/trace?recording=true")
        assert recording_trace.status_code == 200
        assert recording_trace.json() == trace
        unverified = client.get(f"/api/agent-runs/{second_id}/trace?recording=true")
        assert unverified.status_code == 409
        assert unverified.json()["code"] == "trace_unverified"
        assert unknown not in unverified.text
        in_progress = client.get(f"/api/agent-runs/{other_attempt}/trace?recording=true")
        assert in_progress.status_code == 409
        assert in_progress.json()["code"] == "recording_unavailable"

        assert set(archive.namelist()) == {
            "manifest.json",
            "snapshot.json",
            "events.jsonl",
            "traces.jsonl",
            *(f"artifacts/{descriptor['id']}.bin" for descriptor in expected["artifacts"]),
        }
        assert {entry["artifact_id"] for entry in manifest["artifacts"]} == {
            item["id"] for item in expected["artifacts"]
        }
        for entry in manifest["artifacts"]:
            assert entry["status"] == "included"
            content = archive.read(entry["path"])
            served = client.get(f"/api/artifacts/{entry['artifact_id']}/content").json()
            assert content == served["content"].encode("utf-8")
            assert hashlib.sha256(content).hexdigest() == entry["content_hash"]
            assert len(content) == entry["byte_size"]
        for name, integrity in manifest["files"].items():
            content = archive.read(name)
            assert hashlib.sha256(content).hexdigest() == integrity["sha256"]
            assert len(content) == integrity["byte_size"]
        for value in (
            command_secret,
            database_secret,
            authorization,
            cookie,
            unknown,
            folded,
            other_id,
        ):
            assert all(value.encode() not in archive.read(name) for name in archive.namelist())
            assert value not in caplog.text


def test_export_reads_snapshot_and_events_at_the_same_concurrent_commit(
    client, project, monkeypatch
):
    run_id = _start(client, project)
    service = client.app.state.service
    original_project = service._project

    def cancel_after_run_read(session, project_id):
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(_cancel, client, run_id).result(timeout=5)
        return original_project(session, project_id)

    with monkeypatch.context() as patch:
        patch.setattr(service, "_project", cancel_after_run_read)
        exported = client.get(f"/api/runs/{run_id}/export?expected_seq=8")

    assert exported.status_code == 200
    with ZipFile(io.BytesIO(exported.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        snapshot = json.loads(archive.read("snapshot.json"))
        events = _json_lines(archive, "events.jsonl")
    assert manifest["last_event_seq"] == snapshot["last_event_seq"] == len(events) == 8
    assert manifest["run_status"] == snapshot["run"]["status"] == "created"
    current = client.get(f"/api/runs/{run_id}/snapshot?recording=true").json()
    assert current["run"]["status"] == "cancelled"
    assert current["last_event_seq"] == 9
    stale = client.get(f"/api/runs/{run_id}/export?expected_seq=8")
    assert stale.status_code == 409
    assert stale.json()["code"] == "recording_changed"
    assert client.get(f"/api/runs/{run_id}/export?expected_seq=9").status_code == 200


@pytest.mark.parametrize("collision", ["run", "run_id", "cancelled"])
def test_export_rejects_redaction_that_would_change_audit_metadata(client, project, collision):
    run_id = _start(client, project)
    _cancel(client, run_id)
    secret = run_id if collision == "run_id" else collision
    client.app.state.settings.command_token = SecretStr(secret)

    exported = client.get(f"/api/runs/{run_id}/export")

    assert exported.status_code == 409
    assert exported.json()["code"] == "export_redaction_conflict"


def test_full_clinic_recording_exports_all_artifacts_and_provider_audit(client, database, tmp_path):
    service, run, engine, worker = configured_run(database, tmp_path)
    client.app.state.service = service
    saved = drain(service, run, worker)
    assert saved.run.status == "succeeded"
    assert saved.delivery
    provider_calls = saved.usage.request_count
    smoke_calls = len(engine.preview_runtime.smokes)

    exported = client.get(f"/api/runs/{run.id}/export")
    assert exported.status_code == 200
    with ZipFile(io.BytesIO(exported.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        snapshot = json.loads(archive.read("snapshot.json"))
        events = _json_lines(archive, "events.jsonl")
        traces = _json_lines(archive, "traces.jsonl")
        assert snapshot == saved.model_dump(mode="json")
        assert snapshot["last_event_seq"] == events[-1]["seq"] == len(events)
        assert {entry["status"] for entry in manifest["artifacts"]} == {"included"}
        assert len(manifest["artifacts"]) == len(snapshot["artifacts"])
        assert {entry["status"] for entry in traces} == {"included"}
        assert len(traces) == provider_calls
        assert all(entry["trace"]["stop_reason"] for entry in traces)

    assert service.snapshot(run.id, recording=True) == saved
    assert len(engine.preview_runtime.smokes) == smoke_calls
    assert engine.preview_runtime.starts == []


def test_export_checks_size_before_loading_recorded_documents(client, project, monkeypatch):
    run_id = _start(client, project)

    def unexpected_read(*_):
        pytest.fail("Oversized persisted data must be rejected before building the snapshot")

    monkeypatch.setattr(run_archive, "MAX_EXPORT_BYTES", 1024)
    monkeypatch.setattr(client.app.state.service, "_snapshot", unexpected_read)
    response = client.get(f"/api/runs/{run_id}/export")
    assert response.status_code == 413
    assert response.json()["code"] == "export_too_large"


def test_export_checks_that_serialized_entries_fit_the_size_limit(client, project, monkeypatch):
    run_id = _start(client, project)
    path = f"/api/runs/{run_id}/export"
    response = client.get(path)
    assert response.status_code == 200
    with ZipFile(io.BytesIO(response.content)) as archive:
        size = sum(entry.file_size for entry in archive.infolist())
    monkeypatch.setattr(run_archive, "MAX_EXPORT_BYTES", size - 1)
    oversized = client.get(path)
    assert oversized.status_code == 413
    assert oversized.json()["code"] == "export_too_large"


def test_export_withholds_unredacted_content_without_changing_persisted_hash(
    client, database, project
):
    run_id = _start(client, project, mode="test")
    assert Worker(WorkerService(database), owner="unsafe-artifact-worker").run_once()
    _cancel(client, run_id)
    canary = "synthetic-immutable-authorization-canary"
    with database.sessions.begin() as session:
        artifact = session.scalar(select(Artifact).where(Artifact.run_id == run_id))
        artifact_id = artifact.id
        content = f"Authorization: Basic {canary}\n"
        encoded = content.encode()
        digest = hashlib.sha256(encoded).hexdigest()
        artifact.content_text = content
        artifact.content_hash = digest
        artifact.byte_size = len(encoded)

    exported = client.get(f"/api/runs/{run_id}/export")
    assert exported.status_code == 200
    with ZipFile(io.BytesIO(exported.content)) as archive:
        (entry,) = json.loads(archive.read("manifest.json"))["artifacts"]
        assert entry["artifact_id"] == artifact_id
        assert entry["content_hash"] == digest
        assert entry["status"] == "withheld"
        assert entry["path"] is None
        assert all(canary.encode() not in archive.read(name) for name in archive.namelist())
    with database.read() as session:
        persisted = session.get(Artifact, artifact_id)
        assert persisted.content_text == content
        assert persisted.content_hash == digest


def test_export_reports_legacy_content_gaps_and_rejects_changed_artifact_bytes(
    client, database, project, caplog
):
    run_id = _start(client, project, mode="test")
    assert Worker(WorkerService(database), owner="legacy-worker").run_once()
    _cancel(client, run_id)
    path = f"/api/runs/{run_id}/export"
    with database.sessions.begin() as session:
        artifact = session.scalar(select(Artifact).where(Artifact.run_id == run_id))
        artifact_id, original_content = artifact.id, artifact.content_text
        artifact.content_text = None

    exported = client.get(path)
    assert exported.status_code == 200
    with ZipFile(io.BytesIO(exported.content)) as archive:
        (entry,) = json.loads(archive.read("manifest.json"))["artifacts"]
        assert entry["artifact_id"] == artifact_id
        assert entry["status"] == "unavailable"
        assert entry["path"] is None
        assert f"artifacts/{artifact_id}.bin" not in archive.namelist()

    canary = "unexpected-artifact-corruption-canary"
    with database.sessions.begin() as session:
        session.get(Artifact, artifact_id).content_text = original_content + canary
    failed = client.get(path)
    assert failed.status_code == 409
    assert failed.json()["code"] == "artifact_corrupt"
    assert canary not in failed.text
    assert canary not in caplog.text


@pytest.mark.parametrize("corruption", ["gap", "unknown", "wrong_run"])
def test_export_rejects_an_unreadable_journal(client, database, project, corruption, caplog):
    run_id = _start(client, project)
    _cancel(client, run_id)
    canary = "malformed-event-synthetic-canary"
    with database.sessions.begin() as session:
        event = session.scalar(select(Event).where(Event.run_id == run_id, Event.seq == 2))
        if corruption == "gap":
            event.seq = 100
        elif corruption == "unknown":
            event.event_type = canary
        else:
            event.payload = {"task": {**event.payload["task"], "run_id": str(uuid4())}}
    response = client.get(f"/api/runs/{run_id}/export")
    assert response.status_code == 409
    assert response.json()["code"] == "export_corrupt"
    assert canary not in response.text
    assert canary not in caplog.text


def test_export_applies_local_host_and_origin_guards(client, project):
    run_id = _start(client, project)
    path = f"/api/runs/{run_id}/export"
    assert client.get(path, headers={"Host": "rebind.example"}).json()["code"] == "host_forbidden"
    assert client.get(path, headers={"Origin": "null"}).json()["code"] == "origin_forbidden"
    assert client.get(f"/api/runs/{uuid4()}/export").json()["code"] == "not_found"
    invalid = client.get("/api/runs/private-sentinel/export")
    assert invalid.status_code == 422
    assert "private-sentinel" not in invalid.text
