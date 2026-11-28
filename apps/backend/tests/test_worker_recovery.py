import ctypes
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from test_candidate_worker import create_run
from test_supervisor import WAIT_OBJECT_0, WAIT_TIMEOUT, windows_api
from test_tool_runs import command, ready_run
from worker_recovery_process import (
    CRASH_EXIT_CODE,
    CRASH_FILE,
    DISPATCH_FILE,
    LEASE_SECONDS,
    WORKER_OWNER,
)

from codehead.clinic.profile import REPOSITORY_ROOT
from codehead.errors import DomainError
from codehead.llm.provider import ArtifactDraft, ProviderRequest, ProviderResult
from codehead.llm.test_provider import TestProvider
from codehead.persistence.tools import ToolLease
from codehead.runner.execution import ExecutionResult
from codehead.runner.processes import clean_environment, process_tree_factory
from codehead.workflow.worker import Worker
from codehead.workflow.worker_service import Lease, WorkerService

pytestmark = [
    pytest.mark.skipif(os.name != "nt", reason="Windows Job Object recovery regression"),
    pytest.mark.integration,
]


class _DispatchGuard(TestProvider):
    def run(self, request):
        pytest.fail("Recovery dispatched another provider call.")

    def execute(self, request, *, should_stop):
        pytest.fail("Recovery dispatched another Runner command.")


@contextmanager
def _dispatched_worker(database, root, operation):
    with database.read() as session:
        schema = session.scalar(text("SELECT current_schema()"))
    assert schema.startswith("test_") and database.engine.url.database.endswith("_test")
    environment = clean_environment() | {
        "CODEHEAD_TEST_DATABASE_URL": database.engine.url.render_as_string(hide_password=False),
        "CODEHEAD_TEST_SCHEMA": schema,
        "PYTHONPATH": str(REPOSITORY_ROOT / "apps/backend/src"),
    }
    script = Path(__file__).resolve().with_name("worker_recovery_process.py")
    output = root / "worker.log"
    marker = root / DISPATCH_FILE
    with output.open("wb") as log:
        tree = process_tree_factory()(
            [sys.executable, str(script), str(root), operation],
            cwd=root,
            env=environment,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 25
            while not marker.is_file():
                if tree.poll() is not None or time.monotonic() >= deadline:
                    diagnostics = output.read_text(encoding="utf-8")
                    pytest.fail(f"Worker did not reach dispatch: {diagnostics}")
                time.sleep(0.025)
            yield tree, json.loads(marker.read_text(encoding="utf-8"))
        finally:
            tree.stop()


def _crash(tree, root):
    assert tree.poll() is None
    (root / CRASH_FILE).touch()
    assert tree.wait(timeout=10) == CRASH_EXIT_CODE


def _replace_worker(database, root, expires_at):
    assert expires_at is not None
    # A renewal already in flight at exit can commit after the first read.
    time.sleep(LEASE_SECONDS)
    assert expires_at <= datetime.now(UTC)
    dispatch_guard = _DispatchGuard()
    service = WorkerService(
        database,
        workspace_root=root / "candidates",
        preview_data_root=root / "preview",
        tool_runner=dispatch_guard,
    )
    replacement = Worker(service, owner="recovery-worker", provider=dispatch_guard)
    assert replacement.run_once()
    return replacement


def test_worker_process_loss_keeps_provider_outcome_unknown(database, tmp_path):
    service, run = create_run(database)
    with _dispatched_worker(database, tmp_path, "provider") as (tree, boundary):
        running = service.snapshot(run.id)
        (attempt,) = running.agent_runs
        task = next(item for item in running.tasks if item.id == attempt.task_id)
        assert attempt.status == task.status == "running"
        assert task.lease_owner == WORKER_OWNER and task.active_attempt_id == attempt.id
        assert attempt.parameters["dispatched"] is True
        _crash(tree, tmp_path)

    stopped = service.snapshot(run.id)
    stopped_task = next(item for item in stopped.tasks if item.id == task.id)
    assert stopped.agent_runs == running.agent_runs
    replacement = _replace_worker(database, tmp_path, stopped_task.lease_expires_at)
    recovered = service.snapshot(run.id)
    (uncertain,) = recovered.agent_runs
    recovered_task = next(item for item in recovered.tasks if item.id == task.id)
    (decision,) = recovered.decisions
    assert recovered.run.status == recovered_task.status == "blocked"
    assert recovered_task.active_attempt_id is None
    assert recovered_task.fencing_token > task.fencing_token
    assert uncertain.id == attempt.id and uncertain.status == "uncertain"
    assert uncertain.started_at == attempt.started_at and uncertain.finished_at is None
    assert uncertain.error_code == "lease_expired_after_dispatch" and uncertain.error_message
    assert uncertain.provider_request_id is None and uncertain.stop_reason is None
    assert decision.kind == "uncertain_outcome" and decision.attempt_id == attempt.id
    assert decision.status == "open" and decision.blocking
    assert decision.summary == uncertain.error_message
    assert recovered.usage.request_count == 1
    assert recovered.usage.input_tokens is recovered.usage.output_tokens is None
    assert recovered.usage.cost_usd is None
    assert recovered.artifacts == []
    events = service.events(run.id, running.last_event_seq).events
    actions = [event.payload.action for event in events]
    assert actions.count("attempt.uncertain") == 1

    request = ProviderRequest(**boundary["request"])
    result = ProviderResult(
        **{
            **boundary["result"],
            "artifacts": tuple(ArtifactDraft(**draft) for draft in boundary["result"]["artifacts"]),
            "files": (),
        }
    )
    lease = Lease(
        run.id,
        task.id,
        attempt.id,
        WORKER_OWNER,
        task.fencing_token,
        task.input_versions,
        request,
        None,
    )
    with pytest.raises(DomainError) as stale:
        replacement.service.finish(lease, result)
    assert stale.value.code == "stale_attempt"
    assert not replacement.run_once()
    assert service.snapshot(run.id) == recovered


def test_worker_process_loss_stops_owned_runner_and_fences_result(database, tmp_path):
    service, run, _ = ready_run(database, tmp_path / "candidates")
    before = service.snapshot(run.id)
    queued = service.queue_tool(run.id, command(service, run), "recovery-tool", "recovery")
    with _dispatched_worker(database, tmp_path, "runner") as (tree, boundary):
        running = service.snapshot(run.id)
        (tool,) = running.tool_runs
        assert tool.id == queued.id and tool.status == "running" and tool.started_at is not None
        assert tool.lease_owner == WORKER_OWNER
        api = windows_api()
        process = api.OpenProcess(0x00100000, False, boundary["pid"])
        assert process, ctypes.WinError(ctypes.get_last_error())
        try:
            assert api.WaitForSingleObject(process, 0) == WAIT_TIMEOUT
            _crash(tree, tmp_path)
            # Check the nested Runner job before the test's outer job is closed.
            assert api.WaitForSingleObject(process, 5000) == WAIT_OBJECT_0
        finally:
            api.CloseHandle(process)

    (stopped_tool,) = service.tool_runs(run.id)
    assert stopped_tool.status == "running"
    replacement = _replace_worker(database, tmp_path, stopped_tool.lease_expires_at)
    recovered = service.snapshot(run.id)
    (uncertain,) = recovered.tool_runs
    assert uncertain.id == tool.id and uncertain.status == "uncertain"
    assert uncertain.lease_owner is None and uncertain.lease_expires_at is None
    assert uncertain.fencing_token > tool.fencing_token
    assert uncertain.started_at == tool.started_at and uncertain.finished_at is None
    assert uncertain.error_code == "lease_expired_after_dispatch" and uncertain.error_message
    assert uncertain.exit_code is None and uncertain.report is None
    assert uncertain.stdout == uncertain.stderr == ""
    assert recovered.run.status == "blocked"
    (decision,) = [item for item in recovered.decisions if item.kind == "tool_uncertain_outcome"]
    assert decision.tool_run_id == tool.id and decision.status == "open" and decision.blocking
    assert decision.summary == uncertain.error_message
    assert recovered.agent_runs == before.agent_runs and recovered.usage == before.usage
    assert recovered.artifacts == before.artifacts
    events = service.events(run.id, running.last_event_seq).events
    actions = [event.payload.action for event in events]
    assert actions.count("tool.uncertain") == 1

    candidate = running.candidate
    lease = ToolLease(
        run.id,
        WORKER_OWNER,
        tool.fencing_token,
        tool,
        candidate,
        {
            item.relative_path: service.artifact_content(item.artifact_id).content
            for item in candidate.files
        },
        service.artifact_content(candidate.manifest_artifact_id).content,
    )
    result = ExecutionResult(status="succeeded", exit_code=0, process_id=boundary["pid"])
    with pytest.raises(DomainError) as stale:
        replacement.service.finish_tool(lease, result)
    assert stale.value.code == "stale_tool"
    assert not replacement.run_once()
    assert service.snapshot(run.id) == recovered
