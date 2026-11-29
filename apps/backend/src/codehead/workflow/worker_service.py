"""Short, fenced worker transactions; provider calls never hold these sessions."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select

from codehead.clinic.files import (
    ROLE_PATHS,
    FileConflict,
    InvalidFile,
    normalize_relative_path,
    text_hash,
    validate_text,
)
from codehead.clinic.profile import REPOSITORY_ROOT, load_profile
from codehead.clinic.workspace import materialize
from codehead.delivery.runtime import PreviewRuntime
from codehead.errors import DomainError
from codehead.llm.delivery_provider import validate_output as validate_delivery_output
from codehead.llm.live_config import exceeds_reservation, reserve_live
from codehead.llm.live_prompt import LIVE_INSTRUCTIONS_VERSION
from codehead.llm.provider import LiveProviderUnavailable, ProviderFailure, ProviderRequest
from codehead.llm.redaction import redact
from codehead.llm.test_provider import TestProvider
from codehead.persistence.candidates import CandidateStore
from codehead.persistence.delivery import DELIVERY_VERSION, RUNTIME_TOOLS
from codehead.persistence.models import (
    Agent,
    AgentRun,
    Artifact,
    Candidate,
    Decision,
    Project,
    Run,
    Task,
    WorkerHeartbeat,
)
from codehead.persistence.service import ProjectService, identifier, now
from codehead.persistence.tools import SUPPORTED_TOOLS
from codehead.settings import Settings
from codehead.workflow.definition import CANDIDATE_WORKFLOW_VERSIONS, QUALITY_WORKFLOW_VERSIONS
from codehead.workflow.delivery_service import DELIVERY_BUDGET_REASON, DeliveryWorkflow
from codehead.workflow.preview_service import PreviewWorkflow
from codehead.workflow.publication import NEXT_STAGE_REASON, PublicationTransactions
from codehead.workflow.quality_service import QUALITY_BOUNDARY, QualityTransactions

DOCUMENT_ROLES = ("product_manager", "architect", "cto")
LIVE_BUDGET_REASON = "Фактический расход или время вызова Live превысили резерв."
SOURCE_ROLES = ("backend", "frontend")
SUPPORTED_ROLES = DOCUMENT_ROLES + SOURCE_ROLES
QUALITY_ROLES = SUPPORTED_ROLES + ("qa",)
DELIVERY_ROLES = QUALITY_ROLES + ("devops",)
ARTIFACT_KINDS = {
    "product_manager": {"requirements"},
    "architect": {"architecture", "api_contract"},
    "cto": {"decision"},
    "qa": {"test_report", "bug"},
    "devops": {"deployment_package", "runbook"},
}


@dataclass(frozen=True)
class Lease:
    run_id: str
    task_id: str
    attempt_id: str
    owner: str
    fencing_token: int
    input_versions: dict[str, int]
    request: ProviderRequest
    provider: object
    reservation: dict | None = None
    deadline: datetime | None = None


class WorkerService(
    PreviewWorkflow, DeliveryWorkflow, QualityTransactions, PublicationTransactions, ProjectService
):
    def __init__(
        self,
        database,
        *,
        clock=now,
        lease_seconds=30,
        secrets=(),
        step_delay=0,
        workspace_root=None,
        materializer=materialize,
        tool_runner=None,
        package_compiler=None,
        preview_runtime=None,
        preview_data_root=None,
        frame_origins=None,
        live_config=None,
        live_provider=None,
    ):
        super().__init__(database, package_compiler=package_compiler, live_config=live_config)
        if (live_config is None) != (live_provider is None):
            raise ValueError("Live configuration and provider must be supplied together")
        if live_config is not None and (
            live_config.offer.provider != live_provider.name
            or live_config.offer.model != live_provider.model
        ):
            raise ValueError("Live provider does not match the selected configuration")
        self.live_provider = live_provider
        self.live_profile = live_config.offer.configuration_id if live_config else None
        if not 1 <= lease_seconds <= 300:
            raise ValueError("Lease duration must be between 1 and 300 seconds")
        self.clock = clock
        self.lease_seconds = lease_seconds
        self.secrets = secrets
        self.step_delay = step_delay
        self.profile = load_profile()
        self.candidates = CandidateStore(self.profile, clock=clock)
        self.workspace_root = Path(
            workspace_root or REPOSITORY_ROOT / ".data" / "candidates"
        ).absolute()
        self.materializer = materializer
        self.tool_runner = tool_runner
        self.supported_tools = (*SUPPORTED_TOOLS, *RUNTIME_TOOLS)
        self.preview_runtime = preview_runtime or PreviewRuntime(
            compiler=self.package_compiler,
            frame_origins=frame_origins
            if frame_origins is not None
            else Settings().allowed_origins,
        )
        self.preview_data_root = Path(preview_data_root or REPOSITORY_ROOT / ".data" / "preview")

    @staticmethod
    def _supported_roles(run):
        return (
            DELIVERY_ROLES
            if run.workflow_version == DELIVERY_VERSION
            else QUALITY_ROLES
            if run.workflow_version in QUALITY_WORKFLOW_VERSIONS
            else SUPPORTED_ROLES
            if run.workflow_version == "clinic-v2"
            else DOCUMENT_ROLES
        )

    def _register(self, session, owner):
        stamp = self.clock()
        heartbeat = session.get(WorkerHeartbeat, owner)
        if heartbeat is None:
            heartbeat = WorkerHeartbeat(owner=owner, supported_roles=list(DELIVERY_ROLES))
            session.add(heartbeat)
        heartbeat.supported_roles = list(DELIVERY_ROLES)
        heartbeat.supported_tools = list(self.supported_tools)
        heartbeat.live_profile = self.live_profile
        heartbeat.updated_at = stamp
        heartbeat.expires_at = stamp + timedelta(seconds=self.lease_seconds)

    def register(self, owner):
        if not owner or len(owner) > 100:
            raise ValueError("Invalid worker identity")
        with self.database.sessions.begin() as session:
            self._register(session, owner)
            supported_mode = Run.mode == "test"
            if self.live_profile:
                supported_mode = supported_mode | (Run.live_profile == self.live_profile)
            runs = session.scalars(
                select(Run)
                .where(
                    supported_mode,
                    Run.status.in_(["created", "running", "pausing", "paused", "blocked"]),
                )
                .with_for_update(skip_locked=True)
            )
            for run in runs:
                supported = self._supported_roles(run)
                changed = False
                pending = {
                    task.role: task
                    for task in self._tasks(session, run.id)
                    if task.status in {"blocked", "waiting_for_decision"}
                }
                for agent in self._agents(session, run.id):
                    if agent.role in supported:
                        source = agent.role in SOURCE_ROLES
                        version = (
                            LIVE_INSTRUCTIONS_VERSION
                            if run.live_profile
                            else "worker-test-qa-v1"
                            if agent.role == "qa"
                            else "worker-test-devops-v1"
                            if agent.role == "devops"
                            else "worker-test-v2"
                            if source
                            else "worker-test-v1"
                        )
                        operations = [
                            "read_inputs",
                            "propose_files" if source else "propose_artifacts",
                        ]
                        if agent.role == "cto":
                            operations.append("request_decision")
                        if (
                            agent.instructions_version != version
                            or agent.allowed_operations != operations
                        ):
                            agent.instructions_version = version
                            agent.allowed_operations = operations
                            changed = True
                    if agent.role in supported and agent.lifecycle == "offline":
                        agent.lifecycle = "idle"
                        task = pending.get(agent.role)
                        agent.activity = "waiting" if task else None
                        agent.current_task_id = task.id if task else None
                        changed = True
                if changed:
                    self._emit_workflow(session, run, "worker.connected", actor_id=owner)

    def disconnect(self, owner):
        with self.database.sessions.begin() as session:
            heartbeat = session.get(WorkerHeartbeat, owner)
            if heartbeat is not None:
                heartbeat.expires_at = self.clock()
            another = session.scalar(
                select(WorkerHeartbeat.owner)
                .where(WorkerHeartbeat.owner != owner, WorkerHeartbeat.expires_at > self.clock())
                .limit(1)
            )
            if another is None:
                for run in session.scalars(
                    select(Run)
                    .where(Run.status.in_(["created", "running", "pausing", "paused", "blocked"]))
                    .with_for_update()
                ):
                    changed = False
                    for agent in self._agents(session, run.id):
                        if agent.lifecycle != "offline":
                            agent.lifecycle, agent.activity = "offline", None
                            changed = True
                    if changed:
                        self._emit_workflow(session, run, "worker.disconnected", actor_id=owner)
        self.recover_previews(disconnected_owner=owner)

    def _block(self, session, run, tasks, reason, action):
        run.status = "blocked"
        run.blocked_reason = reason
        agents = {agent.role: agent for agent in self._agents(session, run.id)}
        for task in tasks:
            if task.role == "devops" and run.workflow_version == DELIVERY_VERSION:
                delivery = self._delivery(session, run.id)
                if delivery is not None and delivery.status not in {
                    "failed",
                    "cancelled",
                    "blocked",
                }:
                    self._mark_delivery_terminal(delivery, "blocked", reason)
            if task.role == "qa" and run.workflow_version in QUALITY_WORKFLOW_VERSIONS:
                cycle = self._cycle(session, task.id)
                if cycle is not None:
                    self._quality_block(session, run, cycle, reason)
                    continue
            task.status = "blocked"
            task.blocked_reason = reason
            task.record_version += 1
            if task.role in self._supported_roles(run) and agents[task.role].lifecycle == "busy":
                agent = agents[task.role]
                agent.lifecycle = "blocked"
                agent.activity = "waiting"
                agent.current_task_id = task.id
        self._emit_workflow(session, run, action)

    def _live_profile_context(self, run, role):
        profile = self.profile
        if (
            run.profile_version,
            run.profile_hash,
            run.acceptance_suite_hash,
            run.template_hash,
        ) != (profile.id, profile.profile_hash, profile.suite_hash, profile.template_hash):
            raise ProviderFailure(
                "input_version_conflict", "Закреплённый профиль Clinic изменился."
            )
        entry_points = {
            "architect": {"backend/main.py", "frontend/src/main.tsx"},
            "backend": {"backend/main.py"},
            "frontend": {
                "frontend/src/main.tsx",
                "frontend/package.json",
                "frontend/vite.config.ts",
            },
        }.get(role, set())
        return {
            "definition": profile.definition,
            "schemas": profile.schemas if role in {"architect", "backend", "frontend"} else None,
            "template_files": [
                {"relative_path": file.relative_path, "content": file.content}
                for file in profile.template_files
                if file.relative_path in entry_points
            ],
        }

    def _provider_request(self, session, run, task, *, retry_feedback=None):
        request = self._request(session, run, task)
        if not run.live_profile:
            return request
        return replace(
            request,
            max_output_tokens=min(request.max_output_tokens, self.live_config.max_output_tokens),
            profile_version=run.profile_version,
            profile_hash=run.profile_hash,
            acceptance_suite_hash=run.acceptance_suite_hash,
            profile_context=self._live_profile_context(run, task.role),
            retry_feedback=retry_feedback,
        )

    def _request(self, session, run, task):
        project = session.get(Project, run.project_id)
        if project.requirements_version != run.requirements_version:
            raise ProviderFailure("input_version_conflict", "Версия требований изменилась.")
        if task.role == "devops":
            try:
                context, evidence = self._delivery_context(session, run, task)
            except (InvalidFile, ValueError, KeyError, TypeError) as failure:
                raise ProviderFailure(
                    "invalid_delivery_evidence", "Закреплённые доказательства доставки изменились."
                ) from failure
            return ProviderRequest(
                task.role,
                project.name,
                project.description,
                run.requirements_version,
                evidence,
                delivery_context=context,
            )
        tasks = {item.id: item for item in self._tasks(session, run.id)}
        ancestors = set()
        pending = list(task.dependencies)
        while pending:
            dependency = pending.pop()
            if dependency in ancestors:
                continue
            if dependency == task.id or dependency not in tasks:
                raise ProviderFailure("invalid_workflow", "Неверные зависимости задачи.")
            ancestors.add(dependency)
            pending.extend(tasks[dependency].dependencies)
        source = run.workflow_version in CANDIDATE_WORKFLOW_VERSIONS and task.role in SOURCE_ROLES
        repair = source and task.task_type == "backend_repair"
        inputs = []
        for artifact in session.scalars(
            select(Artifact)
            .where(Artifact.run_id == run.id)
            .order_by(Artifact.created_at, Artifact.id)
        ):
            if artifact.task_id not in ancestors:
                continue
            if source and artifact.artifact_type not in {
                "requirements",
                "architecture",
                "api_contract",
                "decision",
                *({"database_schema"} if run.live_profile else set()),
                *({"test_report", "bug", "tool_report"} if repair else set()),
            }:
                continue
            if artifact.content_text is None:
                raise ProviderFailure(
                    "input_unavailable", "Содержимое входного документа недоступно."
                )
            if (
                text_hash(artifact.content_text) != artifact.content_hash
                or len(artifact.content_text.encode("utf-8")) != artifact.byte_size
            ):
                raise ProviderFailure(
                    "input_version_conflict", "Immutable входной документ изменился."
                )
            inputs.append(
                {
                    "id": artifact.id,
                    "version": artifact.version,
                    "artifact_type": artifact.artifact_type,
                    "content": artifact.content_text,
                    "content_hash": artifact.content_hash,
                    "relative_path": artifact.relative_path,
                }
            )
        bases = []
        if source:
            candidate = self.candidates.ensure(session, run)
            current = {file["relative_path"]: file for file in candidate.files}
            for path in sorted(ROLE_PATHS[task.role]):
                file = current.get(path)
                bases.append(
                    {
                        "relative_path": path,
                        "base_hash": file["content_hash"] if file else None,
                        "artifact_id": file["artifact_id"] if file else None,
                        "version": file["version"] if file else None,
                    }
                )
                if file is None:
                    continue
                artifact = session.get(Artifact, file["artifact_id"])
                if (
                    artifact is None
                    or artifact.run_id != run.id
                    or artifact.artifact_type != "source_code"
                    or artifact.relative_path != path
                    or artifact.version != file["version"]
                    or artifact.content_text is None
                    or artifact.content_hash != file["content_hash"]
                ):
                    raise ProviderFailure(
                        "input_unavailable", "Основа прикладного файла недоступна."
                    )
                inputs.append(
                    {
                        "id": artifact.id,
                        "version": artifact.version,
                        "artifact_type": artifact.artifact_type,
                        "content": artifact.content_text,
                        "content_hash": artifact.content_hash,
                        "relative_path": artifact.relative_path,
                    }
                )
        quality_context = None
        if task.role == "qa" and run.workflow_version in QUALITY_WORKFLOW_VERSIONS:
            quality_context = self._quality_context(session, run, task)
            cycle = self._cycle(session, task.id)
            view = self.candidates.view(session, run.id)
            selected = {item["id"] for item in inputs}
            additional = [
                view.manifest_artifact_id,
                *[file.artifact_id for file in view.files],
                *cycle.tool_report_artifact_ids,
            ]
            for artifact_id in additional:
                if artifact_id in selected:
                    continue
                artifact = session.get(Artifact, artifact_id)
                if artifact is None or artifact.run_id != run.id or artifact.content_text is None:
                    raise ProviderFailure("input_unavailable", "Вход QA недоступен.")
                inputs.append(
                    {
                        "id": artifact.id,
                        "version": artifact.version,
                        "artifact_type": artifact.artifact_type,
                        "content": artifact.content_text,
                        "content_hash": artifact.content_hash,
                        "relative_path": artifact.relative_path,
                    }
                )
                selected.add(artifact_id)
            quality_context["input_artifacts"] = [
                {name: item[name] for name in ("id", "version", "artifact_type", "content_hash")}
                for item in inputs
            ]
        return ProviderRequest(
            task.role,
            project.name,
            project.description,
            run.requirements_version,
            tuple(inputs),
            max_output_tokens=65536 if source or task.role == "qa" else 2048,
            candidate_files=tuple(bases),
            profile_version=run.profile_version,
            profile_hash=run.profile_hash,
            acceptance_suite_hash=run.acceptance_suite_hash,
            quality_context=quality_context,
            repair_context={"test_scenario": run.test_scenario, "iteration": task.iteration}
            if repair
            else None,
        )

    def claim(self, owner, provider=None):
        self.register(owner)
        with self.database.sessions.begin() as session:
            run = session.scalar(
                select(Run)
                .where(
                    Run.status.in_(["created", "running"]),
                    Run.cancel_requested.is_(False),
                    Run.pause_requested.is_(False),
                )
                .order_by(Run.created_at)
                .with_for_update(skip_locked=True)
            )
            if run is None:
                return None
            self._accept_in_session(session, run)
            if run.live_profile:
                candidate = session.scalar(select(Candidate).where(Candidate.run_id == run.id))
                if (
                    candidate is not None
                    and candidate.status == "ready"
                    and self._candidate_execution_approved(session, run, candidate)
                ):
                    self._quality_ready(session, run, candidate)
            delivery = self._delivery(session, run.id)
            if self._finish_ready_run(session, run, delivery):
                self._emit_workflow(session, run, "run.succeeded", actor_id=owner)
                return None
            tasks = self._tasks(session, run.id)
            attempts = self._attempts(session, run.id)
            format_retries = {
                attempt.task_id: attempt
                for attempt in attempts
                if attempt.parameters.get("retry_format") is True
            }
            succeeded = {task.id for task in tasks if task.status == "succeeded"}
            ready = [
                task
                for task in tasks
                if (
                    task.status == "queued"
                    or task.status == "running"
                    and (
                        task.role == "qa"
                        and run.workflow_version in QUALITY_WORKFLOW_VERSIONS
                        or task.id in format_retries
                        and task.attempt == format_retries[task.id].number
                    )
                )
                and task.active_attempt_id is None
                and all(dependency in succeeded for dependency in task.dependencies)
                and (
                    task.role != "qa"
                    or run.workflow_version not in QUALITY_WORKFLOW_VERSIONS
                    or self._cycle(session, task.id) is not None
                    and self._cycle(session, task.id).status == "analyzing"
                )
                and (
                    task.role != "devops"
                    or run.workflow_version != DELIVERY_VERSION
                    or delivery is not None
                    and delivery.status == "analyzing"
                )
            ]
            if not ready:
                return None
            if ready[0].role not in self._supported_roles(run):
                if run.workflow_version in CANDIDATE_WORKFLOW_VERSIONS:
                    candidate = session.scalar(select(Candidate).where(Candidate.run_id == run.id))
                    if candidate is not None and candidate.status == "materializing":
                        return None
                self._block(
                    session,
                    run,
                    ready,
                    QUALITY_BOUNDARY
                    if run.workflow_version in QUALITY_WORKFLOW_VERSIONS
                    else NEXT_STAGE_REASON
                    if run.workflow_version == "clinic-v2"
                    else "Следующий этап Clinic Demo ещё не подключён: Backend/Frontend.",
                    "stage.unavailable",
                )
                return None
            task = ready[0]
            retry = format_retries.get(task.id)
            if retry is not None and task.attempt != retry.number:
                retry = None
            limits = run.limits
            if task.role in SOURCE_ROLES and limits["max_files_per_proposal"] < 3:
                self._block(
                    session,
                    run,
                    [task],
                    "Для завершённого предложения инженера нужен лимит хотя бы 3 файла.",
                    "budget.exceeded",
                )
                return None
            reserved = sum(
                attempt.started_at is not None or attempt.status == "created"
                for attempt in attempts
            )
            if (
                reserved >= limits["max_llm_calls"]
                or (self.clock() - run.created_at).total_seconds() >= limits["max_duration_seconds"]
            ):
                self._block(
                    session,
                    run,
                    [task],
                    "Исчерпан лимит запросов или времени запуска.",
                    "budget.exceeded",
                )
                return None
            occupied = self._occupied_slots(session, run)
            if occupied >= limits["max_parallel_tasks"]:
                return None
            live = run.live_profile is not None and run.live_profile == self.live_profile
            if run.live_profile is not None and not live:
                if not self._live_worker_present(session, run.live_profile):
                    self._block(
                        session,
                        run,
                        [task],
                        "Ожидается worker с закреплёнными настройками Live.",
                        "provider_unavailable",
                    )
                return None
            if live:
                selected_provider = self.live_provider
            elif run.mode == "test":
                selected_provider = provider or TestProvider(
                    secrets=self.secrets,
                    delay_seconds=self.step_delay,
                    with_files=run.workflow_version in CANDIDATE_WORKFLOW_VERSIONS,
                )
            else:
                selected_provider = LiveProviderUnavailable()
            decisions = self._decisions(session, run.id)
            reservation = None
            deadline = None
            try:
                feedback = (retry.stop_reason or retry.error_code) if retry else None
                request = self._provider_request(session, run, task, retry_feedback=feedback)
                if live:
                    deadline = run.created_at + timedelta(seconds=limits["max_duration_seconds"])
                prepared = selected_provider.prepare(request)
                prompt = redact(prepared, self.secrets)
                if live:
                    acknowledged = {
                        decision.attempt_id
                        for decision in decisions
                        if decision.kind == "uncertain_outcome"
                        and decision.status == "resolved"
                        and decision.choice == "retry_with_risk"
                    }
                    reservation = reserve_live(
                        self.live_config,
                        prepared,
                        request.max_output_tokens,
                        attempts,
                        limits,
                        acknowledged=acknowledged,
                    )
            except (ProviderFailure, InvalidFile) as failure:
                if failure.code == "budget_exceeded" and occupied:
                    return None
                reason = (
                    "Live-провайдер не подключён. Для проверки процесса выберите тестовый запуск."
                    if failure.code == "provider_unavailable"
                    else str(failure)
                )
                self._block(session, run, [task], reason, failure.code)
                if task.role == "qa":
                    cycle = self._cycle(session, task.id)
                    if cycle is not None:
                        cycle.status, cycle.blocked_reason, cycle.finished_at = (
                            "blocked",
                            reason,
                            self.clock(),
                        )
                return None
            task.input_versions = {item["id"]: item["version"] for item in request.inputs}
            task.attempt += 1
            task.fencing_token += 1
            task.record_version += 1
            task.lease_owner = owner
            task.lease_expires_at = self.clock() + timedelta(seconds=self.lease_seconds)
            task.active_attempt_id = identifier()
            agents = self._agents(session, run.id)
            for agent in agents:
                if (
                    (run.mode == "test" or live)
                    and agent.role in self._supported_roles(run)
                    and agent.lifecycle == "offline"
                ):
                    agent.lifecycle = "idle"
            agent = next(item for item in agents if item.role == task.role)
            agent.lifecycle = "busy"
            agent.activity = {
                "product_manager": "planning",
                "architect": "analyzing",
                "cto": "reviewing",
                "backend": "coding",
                "frontend": "coding",
                "qa": "analyzing",
                "devops": "building",
            }[task.role]
            agent.location = (
                "qa"
                if task.role == "qa"
                else "devops"
                if task.role == "devops"
                else "development"
                if task.role in SOURCE_ROLES
                else "product"
                if task.role == "product_manager"
                else "architecture"
            )
            agent.current_task_id = task.id
            predecessor = next(
                (
                    decision
                    for decision in reversed(decisions)
                    if decision.task_id == task.id
                    and decision.choice in {"retry_with_risk", "retry_files"}
                ),
                None,
            )
            attempt = AgentRun(
                id=task.active_attempt_id,
                run_id=run.id,
                task_id=task.id,
                agent_id=agent.id,
                number=task.attempt,
                fencing_token=task.fencing_token,
                status="created",
                provider=selected_provider.name,
                model=selected_provider.model,
                input_versions=dict(task.input_versions),
                parameters={
                    "mode": run.mode,
                    "max_output_tokens": request.max_output_tokens,
                    "instructions_version": agent.instructions_version,
                    "price_version": self.live_config.pricing.version
                    if live
                    else "not-billable-test-v1",
                    **({"reservation": reservation} if live else {}),
                    "dispatched": False,
                    **(
                        {"quality_context": request.quality_context}
                        if request.quality_context
                        else {}
                    ),
                    **(
                        {"repair_context": request.repair_context} if request.repair_context else {}
                    ),
                    **(
                        {"delivery_context": request.delivery_context["package"]}
                        if request.delivery_context
                        else {}
                    ),
                    **(
                        {
                            "candidate_files": list(request.candidate_files),
                            "profile_version": request.profile_version,
                            "profile_hash": request.profile_hash,
                            "acceptance_suite_hash": request.acceptance_suite_hash,
                        }
                        if task.role in SOURCE_ROLES
                        else {}
                    ),
                },
                created_at=self.clock(),
                redacted_prompt=prompt,
                retry_of_attempt_id=retry.id
                if retry
                else predecessor.attempt_id
                if predecessor
                else None,
                decision_id=predecessor.id if predecessor else None,
            )
            session.add(attempt)
            run.status = "running"
            run.started_at = run.started_at or self.clock()
            run.blocked_reason = None
            self._emit_workflow(session, run, "task.claimed", actor_id=owner, task_id=task.id)
            return Lease(
                run.id,
                task.id,
                attempt.id,
                owner,
                task.fencing_token,
                dict(task.input_versions),
                request,
                selected_provider,
                reservation,
                deadline,
            )

    def _check(self, session, lease, *, statuses=("created", "running")):
        run = self._run(session, lease.run_id, for_update=True)
        task = session.get(Task, lease.task_id)
        attempt = session.get(AgentRun, lease.attempt_id)
        valid = (
            task is not None
            and attempt is not None
            and task.run_id == run.id
            and attempt.task_id == task.id
            and attempt.run_id == run.id
        )
        valid = (
            valid
            and task.active_attempt_id == lease.attempt_id
            and task.lease_owner == lease.owner
            and task.fencing_token == lease.fencing_token
            and attempt.fencing_token == lease.fencing_token
        )
        valid = (
            valid
            and task.lease_expires_at is not None
            and task.lease_expires_at > self.clock()
            and task.input_versions == lease.input_versions
            and attempt.input_versions == lease.input_versions
            and attempt.status in statuses
        )
        valid = valid and task.role == lease.request.role and task.attempt == attempt.number
        if not valid or run.status in {"succeeded", "failed", "cancelled"}:
            raise DomainError("stale_attempt", "Попытка или её lease больше не актуальны.")
        for artifact_id, version in lease.input_versions.items():
            artifact = session.get(Artifact, artifact_id)
            selected = next(
                (item for item in lease.request.inputs if item["id"] == artifact_id), None
            )
            if (
                artifact is None
                or artifact.run_id != run.id
                or artifact.version != version
                or selected is None
                or artifact.content_text != selected["content"]
                or artifact.content_hash != selected["content_hash"]
                or text_hash(artifact.content_text) != artifact.content_hash
            ):
                raise DomainError("stale_attempt", "Входные версии попытки больше не актуальны.")
        project = session.get(Project, run.project_id)
        if project.requirements_version != run.requirements_version:
            raise DomainError("stale_attempt", "Версия требований изменилась.")
        return run, task, attempt

    @staticmethod
    def _release(task):
        task.active_attempt_id = None
        task.lease_owner = None
        task.lease_expires_at = None
        task.record_version += 1

    def begin(self, lease):
        with self.database.sessions.begin() as session:
            run, task, attempt = self._check(session, lease, statuses=("created",))
            if (self.clock() - run.created_at).total_seconds() >= run.limits[
                "max_duration_seconds"
            ]:
                attempt.status, attempt.finished_at = "cancelled", self.clock()
                self._release(task)
                self._block(
                    session,
                    run,
                    [task],
                    "Исчерпан лимит времени перед отправкой запроса.",
                    "budget.exceeded",
                )
                return False
            if (
                run.status not in {"created", "running"}
                or run.cancel_requested
                or run.pause_requested
            ):
                attempt.status = "cancelled"
                attempt.finished_at = self.clock()
                self._release(task)
                agent = session.get(Agent, attempt.agent_id)
                agent.lifecycle, agent.activity, agent.current_task_id = "idle", None, None
                self._emit_workflow(session, run, "task.released", actor_id=lease.owner)
                return False
            task.status = "running"
            task.record_version += 1
            attempt.status = "running"
            attempt.started_at = self.clock()
            attempt.parameters = {**attempt.parameters, "dispatched": True}
            self._emit_workflow(session, run, "task.started", actor_id=lease.owner, task_id=task.id)
            return True

    def heartbeat(self, lease):
        with self.database.sessions.begin() as session:
            run, task, _ = self._check(session, lease)
            self._register(session, lease.owner)
            task.lease_expires_at = self.clock() + timedelta(seconds=self.lease_seconds)
            task.record_version += 1
            self._emit_workflow(
                session, run, "lease.renewed", actor_id=lease.owner, task_id=task.id
            )

    def _decision(self, session, run, task, attempt, *, kind, summary, artifact_ids=()):
        title, choices = {
            "architecture_approval": ("Принять архитектуру?", ["approve", "reject"]),
            "file_conflict": ("Обновить основу файлов?", ["retry_files", "reject"]),
            "uncertain_outcome": (
                "Исход операции неизвестен",
                ["confirm_failed", "retry_with_risk"],
            ),
        }[kind]
        decision = Decision(
            id=identifier(),
            run_id=run.id,
            task_id=task.id,
            attempt_id=attempt.id,
            kind=kind,
            status="open",
            version=1,
            title=title,
            summary=redact(summary, self.secrets),
            choices=choices,
            artifact_ids=list(artifact_ids),
            created_at=self.clock(),
        )
        session.add(decision)
        return decision

    def _save_result(self, attempt, result):
        attempt.finished_at = self.clock()
        attempt.provider_request_id = result.request_id
        attempt.stop_reason = result.stop_reason
        attempt.input_tokens, attempt.output_tokens = result.input_tokens, result.output_tokens
        attempt.cached_tokens = result.cached_tokens
        attempt.cost_usd, attempt.latency_ms = Decimal(str(result.cost_usd)), result.latency_ms
        attempt.redacted_response = redact(result.raw_response, self.secrets)

    def _file_conflict(self, session, run, task, attempt, failure, owner):
        candidate = self.candidates.ensure(session, run)
        attempt.status = "failed"
        attempt.error_code, attempt.error_message = failure.code, str(failure)
        self._release(task)
        task.status, task.blocked_reason = "waiting_for_decision", str(failure)
        run.status, run.blocked_reason = "blocked", str(failure)
        candidate.status, candidate.blocked_reason = "conflict", str(failure)
        candidate.updated_at = self.clock()
        agent = session.get(Agent, attempt.agent_id)
        agent.lifecycle, agent.activity, agent.current_task_id = "blocked", "waiting", task.id
        references = [candidate.manifest_artifact_id] + [
            file["artifact_id"]
            for file in candidate.files
            if file["relative_path"] in ROLE_PATHS[task.role]
        ]
        self._decision(
            session,
            run,
            task,
            attempt,
            kind="file_conflict",
            summary=str(failure),
            artifact_ids=references,
        )
        self._settle_control(session, run)
        self._emit_workflow(
            session, run, "task.waiting_for_decision", actor_id=owner, task_id=task.id
        )

    def finish(self, lease, result):
        import hashlib
        import math

        if result.stop_reason != "stop":
            raise ProviderFailure(
                "incomplete_provider_output",
                "Ответ провайдера не завершён.",
                dispatched=True,
                raw_response=result.raw_response,
                stop_reason=result.stop_reason,
            )
        source = lease.request.role in SOURCE_ROLES
        kinds = [draft.artifact_type for draft in result.artifacts]
        if source:
            try:
                paths = [
                    normalize_relative_path(file.relative_path).casefold() for file in result.files
                ]
                valid = (
                    not result.artifacts
                    and len(paths) == 3
                    and set(paths) == {path.casefold() for path in ROLE_PATHS[lease.request.role]}
                )
                for file in result.files:
                    validate_text(file.content)
            except InvalidFile:
                valid = False
        else:
            expected = ARTIFACT_KINDS[lease.request.role]
            if lease.request.role == "architect" and lease.reservation is not None:
                expected = expected | {"database_schema"}
            valid = (
                (
                    set(kinds) in ({"test_report"}, {"test_report", "bug"})
                    if lease.request.role == "qa"
                    else set(kinds) == expected
                )
                and len(kinds) == len(set(kinds))
                and not result.files
            )
        if not valid:
            raise ProviderFailure(
                "invalid_provider_output",
                "Провайдер вернул неполный или недопустимый набор файлов/документов.",
                dispatched=True,
                raw_response=result.raw_response,
                stop_reason=result.stop_reason,
            )
        if (
            any(
                len(draft.content.encode("utf-8")) > 65536
                or draft.media_type not in {"text/markdown", "application/json", "text/plain"}
                for draft in result.artifacts
            )
            or len(result.raw_response.encode("utf-8")) > 262144
        ):
            raise ProviderFailure(
                "invalid_provider_output",
                "Ответ превышает лимит содержимого.",
                dispatched=True,
                stop_reason=result.stop_reason,
            )
        valid_latency = math.isfinite(result.latency_ms) and result.latency_ms >= 0
        if not valid_latency or (
            lease.reservation is None
            and (result.cost_usd, result.input_tokens, result.output_tokens) != (0, 0, 0)
        ):
            raise ProviderFailure(
                "invalid_provider_output",
                "Провайдер вернул неверный usage.",
                dispatched=True,
                stop_reason=result.stop_reason,
            )
        if lease.reservation is not None:
            usage = result.reported_usage()
            if usage is None:
                raise ProviderFailure(
                    "provider_usage_unknown", "Расход вызова Live неизвестен.", dispatched=True
                )
            if exceeds_reservation(usage, lease.reservation) or self.clock() >= lease.deadline:
                raise ProviderFailure(
                    "budget_exceeded",
                    LIVE_BUDGET_REASON,
                    dispatched=True,
                    raw_response=result.raw_response,
                    stop_reason=result.stop_reason,
                )
        with self.database.sessions.begin() as session:
            run, task, attempt = self._check(session, lease, statuses=("running",))
            if task.role == "qa" and not run.cancel_requested:
                self._validate_quality_result(session, run, task, result)
            self._save_result(attempt, result)
            if task.role == "devops" and not run.cancel_requested:
                if self._remaining_duration(run) <= 0:
                    attempt.status = "succeeded"
                    self._release(task)
                    self._block(session, run, [task], DELIVERY_BUDGET_REASON, "budget.exceeded")
                    self._settle_control(session, run)
                    return
                try:
                    current = self._provider_request(
                        session, run, task, retry_feedback=lease.request.retry_feedback
                    )
                    if current != lease.request:
                        raise ProviderFailure(
                            "invalid_delivery_evidence", "Источники DevOps изменились."
                        )
                    validate_delivery_output(current, result)
                except ProviderFailure as failure:
                    raise ProviderFailure(
                        failure.code,
                        failure.message,
                        dispatched=True,
                        raw_response=result.raw_response,
                        stop_reason=result.stop_reason,
                    ) from failure
            if source and not run.cancel_requested:
                try:
                    self.candidates.apply(
                        session,
                        run,
                        task,
                        attempt,
                        tuple(
                            file.model_copy(update={"content": redact(file.content, self.secrets)})
                            for file in result.files
                        ),
                        input_versions=lease.input_versions,
                    )
                except FileConflict as failure:
                    self._file_conflict(session, run, task, attempt, failure, lease.owner)
                    return
                except InvalidFile as failure:
                    raise ProviderFailure(
                        failure.code,
                        str(failure),
                        dispatched=True,
                        raw_response=result.raw_response,
                        stop_reason=result.stop_reason,
                    ) from failure
            attempt.status = "succeeded"
            agent = next(
                item for item in self._agents(session, run.id) if item.id == attempt.agent_id
            )
            self._release(task)
            if run.cancel_requested:
                task.status = "cancelled"
                agent.lifecycle, agent.activity, agent.current_task_id = "idle", None, None
                self._settle_control(session, run)
                self._emit_workflow(session, run, "run.cancelled", actor_id=lease.owner)
                return
            artifact_ids = []
            for draft in result.artifacts:
                content = (
                    redact(draft.content, self.secrets)
                    .removeprefix("\ufeff")
                    .replace("\r\n", "\n")
                    .replace("\r", "\n")
                )
                data = content.encode("utf-8")
                artifact_id = identifier()
                extension = "json" if draft.media_type == "application/json" else "md"
                artifact = Artifact(
                    id=artifact_id,
                    run_id=run.id,
                    task_id=task.id,
                    artifact_type=draft.artifact_type,
                    version=1,
                    content_hash=hashlib.sha256(data).hexdigest(),
                    relative_path=f"runs/{run.id}/artifacts/{artifact_id}.{extension}",
                    author_role=task.role,
                    input_versions=dict(lease.input_versions),
                    created_at=self.clock(),
                    provenance={
                        "origin": "llm" if run.live_profile else "test",
                        "producer_id": attempt.id,
                        "parent_artifact_id": None,
                    },
                    media_type=draft.media_type,
                    byte_size=len(data),
                    content_text=content,
                )
                session.add(artifact)
                artifact_ids.append(artifact_id)
            task.status = "succeeded"
            agent.lifecycle, agent.activity, agent.current_task_id = "idle", None, None
            action = "task.succeeded"
            if task.role == "cto":
                task.status = "waiting_for_decision"
                run.status, run.blocked_reason = (
                    "blocked",
                    "Ожидается решение автора об архитектуре.",
                )
                agent.lifecycle, agent.activity, agent.location, agent.current_task_id = (
                    "blocked",
                    "waiting",
                    "meeting",
                    task.id,
                )
                self._decision(
                    session,
                    run,
                    task,
                    attempt,
                    kind="architecture_approval",
                    summary=result.summary,
                    artifact_ids=artifact_ids,
                )
                action = "task.waiting_for_decision"
            elif source:
                self._candidate_progress(session, run)
            elif task.role == "qa":
                self._quality_completed(session, run, task, artifact_ids)
            elif task.role == "devops":
                action = self._delivery_completed(session, run, task, artifact_ids)
            self._settle_control(session, run)
            self._emit_workflow(session, run, action, actor_id=lease.owner, task_id=task.id)

    def fail(self, lease, failure):
        with self.database.sessions.begin() as session:
            run, task, attempt = self._check(session, lease)
            attempt.status = (
                "uncertain"
                if failure.uncertain
                else "failed"
                if failure.dispatched
                else "cancelled"
            )
            attempt.finished_at = None if failure.uncertain else self.clock()
            attempt.error_code, attempt.error_message = (
                failure.code,
                redact(failure.message, self.secrets),
            )
            exceeded = (
                lease.reservation is not None
                and failure.usage is not None
                and exceeds_reservation(failure.usage, lease.reservation)
            )
            if exceeded and not failure.uncertain:
                attempt.error_code, attempt.error_message = "budget_exceeded", LIVE_BUDGET_REASON
            attempt.parameters = {**attempt.parameters, "dispatched": failure.dispatched}
            attempt.stop_reason = failure.stop_reason
            attempt.provider_request_id = failure.request_id
            attempt.latency_ms = failure.latency_ms
            if failure.usage is not None:
                attempt.input_tokens = failure.usage.input_tokens
                attempt.output_tokens = failure.usage.output_tokens
                attempt.cached_tokens = failure.usage.cached_tokens
                attempt.cost_usd = Decimal(str(failure.usage.cost_usd))
            attempt.redacted_response = (
                redact(failure.raw_response, self.secrets)
                if failure.raw_response and len(failure.raw_response.encode("utf-8")) <= 262144
                else None
            )
            self._release(task)
            if (
                lease.reservation is not None
                and attempt.number == 1
                and failure.dispatched
                and not failure.uncertain
                and failure.usage is not None
                and not exceeded
                and not run.cancel_requested
                and self.clock() < lease.deadline
                and (
                    failure.code == "invalid_provider_output"
                    or failure.code == "incomplete_provider_output"
                    and failure.stop_reason == "max_output_tokens"
                )
            ):
                attempt.parameters = {**attempt.parameters, "retry_format": True}
                agent = session.get(Agent, attempt.agent_id)
                agent.lifecycle, agent.activity, agent.current_task_id = "idle", "waiting", task.id
                self._settle_control(session, run)
                self._emit_workflow(
                    session, run, "attempt.format_retry", actor_id=lease.owner, task_id=task.id
                )
                return
            task.status = "blocked" if failure.uncertain or not failure.dispatched else "failed"
            task.blocked_reason = attempt.error_message
            if task.role == "qa":
                cycle = self._cycle(session, task.id)
                if cycle is not None:
                    cycle.status, cycle.blocked_reason, cycle.finished_at = (
                        "blocked",
                        attempt.error_message,
                        self.clock(),
                    )
            if task.role == "devops":
                self._mark_delivery_terminal(
                    self._delivery(session, run.id),
                    "blocked" if failure.uncertain or not failure.dispatched else "failed",
                    attempt.error_message,
                )
            run.status, run.blocked_reason = "blocked", attempt.error_message
            agent = next(
                item for item in self._agents(session, run.id) if item.id == attempt.agent_id
            )
            agent.lifecycle, agent.activity = (
                "blocked" if failure.uncertain else "failed",
                "waiting",
            )
            if failure.uncertain:
                self._decision(
                    session,
                    run,
                    task,
                    attempt,
                    kind="uncertain_outcome",
                    summary=attempt.error_message,
                )
            if task.role in SOURCE_ROLES:
                self._candidate_progress(session, run)
            self._settle_control(session, run)
            self._emit_workflow(
                session,
                run,
                "run.cancelled"
                if run.status == "cancelled"
                else "attempt.uncertain"
                if failure.uncertain
                else "task.failed",
                actor_id=lease.owner,
                task_id=task.id,
            )

    def recover(self):
        recovered = self.recover_previews()
        with self.database.sessions.begin() as session:
            runs = list(
                session.scalars(
                    select(Run)
                    .where(Run.status.in_(["created", "running", "pausing", "paused", "blocked"]))
                    .with_for_update(skip_locked=True)
                )
            )
            for run in runs:
                recovered += self._recover_tools(session, run)
                recovered += self._recover_publication(session, run)
                recovered += self._recover_delivery(session, run)
                connected = (
                    session.scalar(
                        select(WorkerHeartbeat.owner)
                        .where(WorkerHeartbeat.expires_at > self.clock())
                        .limit(1)
                    )
                    is not None
                )
                if not connected:
                    changed = False
                    for agent in self._agents(session, run.id):
                        if agent.lifecycle != "offline":
                            agent.lifecycle, agent.activity = "offline", None
                            changed = True
                    if changed:
                        self._emit_workflow(session, run, "worker.disconnected")
                for task in self._tasks(session, run.id):
                    if (
                        task.active_attempt_id is None
                        or task.lease_expires_at is None
                        or task.lease_expires_at > self.clock()
                    ):
                        continue
                    attempt = session.get(AgentRun, task.active_attempt_id)
                    if attempt is None or attempt.status not in {"created", "running"}:
                        continue
                    agent = next(
                        item
                        for item in self._agents(session, run.id)
                        if item.id == attempt.agent_id
                    )
                    sent = attempt.status == "running"
                    attempt.status = "uncertain" if sent else "cancelled"
                    attempt.finished_at = None if sent else self.clock()
                    attempt.error_code = (
                        "lease_expired_after_dispatch" if sent else "lease_expired_before_dispatch"
                    )
                    attempt.error_message = (
                        "Исход операции неизвестен после потери worker."
                        if sent
                        else "Подготовка прервана до отправки запроса."
                    )
                    task.fencing_token += 1
                    self._release(task)
                    agent.lifecycle, agent.activity, agent.current_task_id = "offline", None, None
                    if sent:
                        task.status, task.blocked_reason = "blocked", attempt.error_message
                        run.status, run.blocked_reason = "blocked", attempt.error_message
                        if task.role == "qa" and run.workflow_version in QUALITY_WORKFLOW_VERSIONS:
                            cycle = self._cycle(session, task.id)
                            if cycle is not None:
                                cycle.status, cycle.blocked_reason, cycle.finished_at = (
                                    "blocked",
                                    attempt.error_message,
                                    self.clock(),
                                )
                        if task.role == "devops":
                            self._mark_delivery_terminal(
                                self._delivery(session, run.id), "blocked", attempt.error_message
                            )
                        self._decision(
                            session,
                            run,
                            task,
                            attempt,
                            kind="uncertain_outcome",
                            summary=attempt.error_message,
                        )
                        if task.role in SOURCE_ROLES:
                            self._candidate_progress(session, run)
                    recovered += 1
                    self._settle_control(session, run)
                    self._emit_workflow(
                        session,
                        run,
                        "attempt.uncertain" if sent else "attempt.recovered",
                        task_id=task.id,
                    )
        return recovered

    def accept_decisions(self):
        accepted = 0
        with self.database.sessions.begin() as session:
            for run in session.scalars(
                select(Run)
                .where(Run.status.in_(["created", "running"]))
                .with_for_update(skip_locked=True)
            ):
                accepted += self._accept_in_session(session, run)
        return accepted

    def _accept_in_session(self, session, run):
        accepted = 0
        for decision in self._decisions(session, run.id):
            task = session.get(Task, decision.task_id)
            if (
                decision.kind != "architecture_approval"
                or decision.status != "resolved"
                or decision.choice != "approve"
                or task.status != "queued"
                or task.active_attempt_id is not None
            ):
                continue
            task.status = "running"
            task.record_version += 1
            agent = next(item for item in self._agents(session, run.id) if item.role == task.role)
            agent.lifecycle, agent.activity, agent.current_task_id = "busy", "reviewing", task.id
            self._emit_workflow(session, run, "task.accepted", task_id=task.id)
            task.status, task.blocked_reason = "succeeded", None
            task.record_version += 1
            agent.lifecycle, agent.activity, agent.current_task_id = "idle", None, None
            self._emit_workflow(session, run, "task.succeeded", task_id=task.id)
            accepted += 1
        return accepted
