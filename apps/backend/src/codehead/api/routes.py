"""Short HTTP operations. No workflow or LLM calls are executed here."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import Response
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from codehead.api.parameters import ResourceId
from codehead.contracts import (
    AgentRunView,
    ArtifactContent,
    ArtifactView,
    AttemptTrace,
    CandidateView,
    CapabilitiesResponse,
    Capability,
    CreateProject,
    DecisionResolution,
    DecisionView,
    EventsPage,
    PreviewCommand,
    PreviewSessionView,
    PreviewView,
    ProjectView,
    RunCommand,
    RunView,
    SessionInfo,
    Snapshot,
    StartRun,
    ToolCommand,
    ToolRunView,
    UsageSummary,
)
from codehead.errors import DomainError
from codehead.persistence.delivery import RUNTIME_TOOLS
from codehead.persistence.service import ProjectService
from codehead.persistence.tools import SUPPORTED_TOOLS
from codehead.workflow.definition import ROLE_DEFINITIONS

router = APIRouter()


def get_service(request: Request) -> ProjectService:
    if request.app.state.service is None:
        raise DomainError(
            "dependency_unavailable",
            "PostgreSQL не настроен. Запустите npm run dev.",
            status=503,
            retriable=True,
        )
    return request.app.state.service


Service = Annotated[ProjectService, Depends(get_service)]
CommandKey = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$"),
]


def database_status(request: Request) -> str:
    database = request.app.state.database
    if database is None:
        return "unconfigured"
    try:
        database.ping()
    except OperationalError:
        return "unavailable"
    return "ready"


def worker_ready(
    request: Request, *, required_roles=(), required_tools=(), require_single=False
) -> bool:
    service = request.app.state.service
    if service is None:
        return False
    try:
        return service.worker_connected(
            required_roles=required_roles,
            required_tools=required_tools,
            require_single=require_single,
        )
    except OperationalError:
        return False


@router.get("/health")
def health(request: Request):
    return {
        "status": "ok",
        "service": "codehead",
        "version": "0.1.0",
        "stage": "worker" if worker_ready(request) else "foundation",
        "database": database_status(request),
        "command_security": "ready"
        if request.app.state.settings.command_token.get_secret_value()
        else "unconfigured",
    }


@router.get("/api/capabilities", response_model=CapabilitiesResponse)
def capabilities(request: Request):
    ready = database_status(request) == "ready"
    persistence = "available" if ready else "degraded"
    reason = None if ready else "Нет подключения к PostgreSQL."
    connected = ready and worker_ready(request)
    first_roles = ready and worker_ready(
        request, required_roles=("product_manager", "architect", "cto")
    )
    engineers = ready and worker_ready(request, required_roles=("backend", "frontend"))
    runner = ready and worker_ready(request, required_tools=SUPPORTED_TOOLS)
    quality = ready and worker_ready(
        request,
        required_roles=("product_manager", "architect", "cto", "backend", "frontend", "qa"),
        required_tools=SUPPORTED_TOOLS,
        require_single=True,
    )
    delivery = ready and worker_ready(
        request,
        required_roles=(
            "product_manager",
            "architect",
            "cto",
            "backend",
            "frontend",
            "qa",
            "devops",
        ),
        required_tools=(*SUPPORTED_TOOLS, *RUNTIME_TOOLS),
        require_single=True,
    )
    live_start = request.app.state.service.live_start() if ready else None
    return CapabilitiesResponse(
        stage="worker" if connected else "foundation",
        roles=list(ROLE_DEFINITIONS),
        live_start=live_start,
        capabilities=[
            Capability(id="persistence", status=persistence, reason=reason),
            Capability(id="event_stream", status=persistence, reason=reason),
            Capability(id="durable_queue", status=persistence, reason=reason),
            Capability(
                id="worker",
                status="available" if connected else "disabled",
                reason=None
                if connected
                else "Worker не подключён. Запустите приложение через npm run dev.",
            ),
            Capability(
                id="test_execution",
                status="available" if first_roles else "disabled",
                reason="Ответы заглушки, без внешних LLM-вызовов."
                if first_roles
                else "Для тестового процесса нужен worker с PM, Architect и CTO.",
            ),
            Capability(
                id="first_roles",
                status="available" if first_roles else "disabled",
                reason="Тестовая цепочка PM → Architect → CTO с решением автора.",
            ),
            Capability(
                id="candidate_files",
                status="available" if engineers else "disabled",
                reason="После решения CTO тестовые Backend/Frontend предлагают отдельные файлы "
                "Clinic Demo. Их версии и происхождение сохраняются в manifest."
                if engineers
                else "Worker с тестовыми Backend/Frontend не подключён. Перезапустите npm run dev.",
            ),
            Capability(
                id="qa_execution",
                status="available" if quality else "disabled",
                reason=("Clinic после пяти test-ролей выполняет три проверки, QA и до двух repair.")
                if quality
                else "Для QA нужен worker с шестью test-ролями и тремя инструментами.",
            ),
            Capability(
                id="delivery",
                status="available" if delivery else "disabled",
                reason="Clinic v4 публикует пакет после QA, smoke и DevOps."
                if delivery
                else "Для подготовки пакета нужен worker Clinic v4.",
            ),
            Capability(
                id="preview",
                status="available" if delivery else "disabled",
                reason="Проверенный Clinic Demo запускается локально по команде."
                if delivery
                else "Для локального preview нужен worker Clinic v4.",
            ),
            Capability(
                id="live_generation",
                status="available" if live_start else "disabled",
                reason=None
                if live_start
                else reason
                or request.app.state.live_reason
                or "Ожидается worker с настройками Live.",
            ),
            Capability(
                id="runner",
                status="available" if runner else "disabled",
                reason=(
                    "Ручные validate_backend, test_backend и build_frontend "
                    "для закреплённой версии кандидата, изоляция process_only."
                )
                if runner
                else ("Worker с validate_backend, test_backend и build_frontend не подключён."),
            ),
            Capability(id="replay", status=persistence, reason=reason),
            Capability(
                id="security", status="planned", reason="Security Agent относится к диплому."
            ),
            Capability(id="research", status="planned", reason="Исследования относятся к диплому."),
            Capability(
                id="meetings", status="planned", reason="Обсуждения агентов относятся к диплому."
            ),
            Capability(id="git", status="planned", reason="GitGateway ещё не подключён."),
            Capability(
                id="semantic_memory",
                status="planned",
                reason="Семантическая память ещё не подключена.",
            ),
        ],
    )


@router.get("/api/session", response_model=SessionInfo)
def session_info(request: Request):
    if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
        raise DomainError("origin_forbidden", "Контекст страницы не разрешён.", status=403)
    token = request.app.state.settings.command_token.get_secret_value()
    if not token:
        raise DomainError(
            "dependency_unavailable",
            "Токен команд не настроен. Используйте npm run dev.",
            status=503,
        )
    return SessionInfo(command_token=token)


@router.post("/api/projects", response_model=ProjectView, status_code=201)
def create_project(command: CreateProject, service: Service, idempotency_key: CommandKey):
    return service.create_project(command, idempotency_key)


@router.get("/api/projects", response_model=list[ProjectView])
def list_projects(service: Service):
    return service.list_projects()


@router.get("/api/projects/{project_id}/runs", response_model=list[RunView])
def list_runs(project_id: ResourceId, service: Service):
    return service.list_runs(project_id)


@router.post("/api/projects/{project_id}/runs", response_model=RunView, status_code=201)
def start_run(
    project_id: ResourceId,
    command: StartRun,
    request: Request,
    service: Service,
    idempotency_key: CommandKey,
):
    return service.start_run(project_id, command, idempotency_key, request.state.correlation_id)


@router.get("/api/runs/{run_id}/snapshot", response_model=Snapshot)
def snapshot(run_id: ResourceId, service: Service, recording: Annotated[bool, Query()] = False):
    return service.snapshot(run_id, recording=recording)


@router.get("/api/runs/{run_id}/events", response_model=EventsPage)
def events(
    run_id: ResourceId,
    service: Service,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    recording: Annotated[bool, Query()] = False,
):
    return service.events(run_id, after_seq, limit, recording=recording)


def _audit_secrets(request: Request, service: ProjectService) -> tuple[str, ...]:
    settings = request.app.state.settings
    database_url = settings.database_url.get_secret_value()
    configured_password = make_url(database_url).password if database_url else None
    return tuple(
        value
        for value in (
            settings.command_token.get_secret_value(),
            settings.llm_api_key.get_secret_value(),
            configured_password,
            service.database.engine.url.password,
        )
        if value
    )


@router.get("/api/runs/{run_id}/export", response_class=Response)
def run_export(
    run_id: ResourceId,
    request: Request,
    service: Service,
    expected_seq: Annotated[int | None, Query(ge=1)] = None,
):
    return Response(
        service.run_export(
            run_id, expected_seq=expected_seq, secrets=_audit_secrets(request, service)
        ),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="codehead-run-{run_id}.zip"'},
    )


@router.post("/api/runs/{run_id}/commands", response_model=RunView)
def run_command(
    run_id: ResourceId,
    command: RunCommand,
    request: Request,
    service: Service,
    idempotency_key: CommandKey,
):
    return service.run_command(run_id, command, idempotency_key, request.state.correlation_id)


@router.get("/api/runs/{run_id}/usage", response_model=UsageSummary)
def usage(run_id: ResourceId, service: Service):
    return service.usage(run_id)


@router.get("/api/runs/{run_id}/agent-runs", response_model=list[AgentRunView])
def agent_runs(run_id: ResourceId, service: Service):
    return service.agent_runs(run_id)


@router.get("/api/runs/{run_id}/artifacts", response_model=list[ArtifactView])
def artifacts(run_id: ResourceId, service: Service):
    return service.artifacts(run_id)


@router.get("/api/runs/{run_id}/candidate", response_model=CandidateView | None)
def candidate(run_id: ResourceId, service: Service):
    return service.candidate(run_id)


@router.get("/api/runs/{run_id}/tools", response_model=list[ToolRunView])
def tool_runs(run_id: ResourceId, service: Service):
    return service.tool_runs(run_id)


@router.get("/api/runs/{run_id}/preview", response_model=PreviewView)
def preview(run_id: ResourceId, service: Service):
    return service.preview(run_id)


@router.post(
    "/api/runs/{run_id}/preview/commands", response_model=PreviewSessionView, status_code=202
)
def preview_command(
    run_id: ResourceId,
    command: PreviewCommand,
    request: Request,
    service: Service,
    idempotency_key: CommandKey,
):
    return service.preview_command(run_id, command, idempotency_key, request.state.correlation_id)


@router.get("/api/runs/{run_id}/delivery/{package_id}/archive", response_class=Response)
def delivery_archive(run_id: ResourceId, package_id: ResourceId, service: Service):
    delivery, content = service.delivery_archive(run_id, package_id)
    return Response(
        content,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="clinic-{delivery.id}.zip"',
            "ETag": f'"{delivery.package_archive_hash}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/api/runs/{run_id}/tools/commands", response_model=ToolRunView, status_code=202)
def tool_command(
    run_id: ResourceId,
    command: ToolCommand,
    request: Request,
    service: Service,
    idempotency_key: CommandKey,
):
    return service.queue_tool(run_id, command, idempotency_key, request.state.correlation_id)


@router.get("/api/agent-runs/{attempt_id}/trace", response_model=AttemptTrace)
def attempt_trace(
    attempt_id: ResourceId,
    request: Request,
    service: Service,
    recording: Annotated[bool, Query()] = False,
):
    secrets = _audit_secrets(request, service) if recording else ()
    return service.attempt_trace(attempt_id, recording=recording, secrets=secrets)


@router.get("/api/runs/{run_id}/decisions", response_model=list[DecisionView])
def decisions(run_id: ResourceId, service: Service):
    return service.decisions(run_id)


@router.post("/api/decisions/{decision_id}/resolve", response_model=RunView)
def resolve_decision(
    decision_id: ResourceId,
    command: DecisionResolution,
    request: Request,
    service: Service,
    idempotency_key: CommandKey,
):
    return service.resolve_decision(
        decision_id, command, idempotency_key, request.state.correlation_id
    )


@router.get("/api/artifacts/{artifact_id}", response_model=ArtifactView)
def artifact(artifact_id: ResourceId, service: Service):
    return service.artifact(artifact_id)


@router.get("/api/artifacts/{artifact_id}/content", response_model=ArtifactContent)
def artifact_content(artifact_id: ResourceId, service: Service):
    return service.artifact_content(artifact_id)
