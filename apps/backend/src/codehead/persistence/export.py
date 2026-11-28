"""Build a bounded audit archive from an existing PostgreSQL read transaction."""

import hashlib
import io
import json
import re
from uuid import UUID
from zipfile import ZipFile, ZipInfo

from sqlalchemy import Text, cast, func, select

from codehead.clinic.files import HASH_PATTERN
from codehead.contracts import AttemptTrace
from codehead.errors import DomainError
from codehead.llm.redaction import redact
from codehead.persistence.models import AgentRun, Artifact, Event

MAX_EXPORT_BYTES = 32 * 1024 * 1024
MAX_EXPORT_EVENTS = 10_000
MAX_EXPORT_RECORDS = 2048
SUPPORTED_REDACTION = "redaction-v1"
FOLDED_HEADER = re.compile(
    r"(?P<name>\b(?:authorization|proxy-authorization|cookie|set-cookie)\b)[ \t]*:"
    r"[^\r\n]*(?:(?:\r\n|\n|\r)[ \t]+[^\r\n]*)+",
    re.IGNORECASE,
)
FREE_FORM_FIELDS = frozenset({"parameters", "report"})
AUDIT_FIELDS = frozenset({"id", "input_versions", "stop_reason", "redaction_version"})
RUN_ENTITIES = (
    "task",
    "tasks",
    "agents",
    "artifacts",
    "agent_runs",
    "decisions",
    "candidate",
    "tool_runs",
    "quality_cycles",
    "delivery",
    "preview_sessions",
)


def export_corrupt():
    return DomainError("export_corrupt", "Сохранённые данные запуска повреждены.")


def _redaction_conflict():
    return DomainError(
        "export_redaction_conflict", "Скрытие секретов изменило бы служебные данные записи."
    )


def _check_size(size):
    if size > MAX_EXPORT_BYTES:
        raise DomainError(
            "export_too_large", "Размер данных запуска превышает предел экспорта.", status=413
        )


def check_export_input(session, run):
    for model, limit in (
        (Event, MAX_EXPORT_EVENTS),
        (Artifact, MAX_EXPORT_RECORDS),
        (AgentRun, MAX_EXPORT_RECORDS),
    ):
        count = session.scalar(
            select(func.count()).select_from(model).where(model.run_id == run.id)
        )
        if count > limit:
            raise DomainError(
                "export_too_large", "Число записей запуска превышает предел экспорта.", status=413
            )
    if run.last_event_seq > MAX_EXPORT_EVENTS:
        raise export_corrupt()

    total = 0
    for model, fields in (
        (Event, (cast(Event.payload, Text),)),
        (Artifact, (Artifact.content_text,)),
        (AgentRun, (AgentRun.redacted_prompt, AgentRun.redacted_response)),
    ):
        sizes = [func.coalesce(func.sum(func.octet_length(field)), 0) for field in fields]
        total += sum(session.execute(select(*sizes).where(model.run_id == run.id)).one())
        _check_size(total)


def verified_artifact_bytes(artifact):
    if artifact.content_text is None:
        return None
    data = artifact.content_text.encode("utf-8")
    if (
        hashlib.sha256(data).hexdigest() != artifact.content_hash
        or len(data) != artifact.byte_size
        or not artifact.media_type
    ):
        raise DomainError(
            "artifact_corrupt", "Хэш, размер или тип артефакта не совпадает с записью."
        )
    return data


def _safe_text(value, secrets):
    def mask_folded(match):
        name = match["name"]
        reason = "cookies" if "cookie" in name.lower() else "authorization"
        return f"{name}: [REDACTED:{reason}]"

    return redact(FOLDED_HEADER.sub(mask_folded, value), secrets)


def _safe_value(value, secrets, *, free_form=False):
    if isinstance(value, str):
        return _safe_text(value, secrets)
    if isinstance(value, list):
        return [_safe_value(item, secrets, free_form=free_form) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            safe_key = _safe_text(key, secrets)
            if safe_key in result or (not free_form and safe_key != key):
                raise _redaction_conflict()
            free_form_field = not free_form and key in FREE_FORM_FIELDS
            safe = _safe_value(item, secrets, free_form=free_form or free_form_field)
            if free_form_field and isinstance(safe, dict):
                safe = json.loads(redact(json.dumps(safe, ensure_ascii=False), secrets))
            audit_field = key in AUDIT_FIELDS or key.endswith(("_id", "_ids", "_hash", "_at"))
            if not free_form and audit_field and safe != item:
                raise _redaction_conflict()
            result[safe_key] = safe
        return result
    return value


def _safe_document(model, secrets):
    original = model.model_dump(mode="json")
    safe = _safe_value(original, secrets)
    if safe != original:
        try:
            type(model).model_validate(safe)
        except ValueError:
            raise _redaction_conflict() from None
    return safe


def _json_bytes(value):
    return (
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        + "\n"
    ).encode("utf-8")


def _json_lines(values):
    buffer = io.BytesIO()
    for value in values:
        line = _json_bytes(value)
        _check_size(buffer.tell() + len(line))
        buffer.write(line)
    return buffer.getvalue()


def _event_documents(snapshot, records, adapter, secrets):
    run_id, project_id = snapshot.run.id, snapshot.project.id
    count = 0
    for count, record in enumerate(records, start=1):
        if (
            record.seq != count
            or record.seq > snapshot.last_event_seq
            or record.run_id != run_id
            or record.project_id != project_id
        ):
            raise export_corrupt()
        event = adapter.validate_python(record, from_attributes=True)
        _check_event_payload(event.payload, run_id, project_id)
        yield _safe_document(event, secrets)
    if count != snapshot.last_event_seq:
        raise export_corrupt()


def _check_event_payload(payload, run_id, project_id):
    project = getattr(payload, "project", None)
    run = getattr(payload, "run", None)
    if project is not None and project.id != project_id:
        raise export_corrupt()
    if run is not None and (run.id, run.project_id) != (run_id, project_id):
        raise export_corrupt()
    for field in RUN_ENTITIES:
        value = getattr(payload, field, None)
        if value is None:
            continue
        entities = value if isinstance(value, list) else (value,)
        if any(entity.run_id != run_id for entity in entities):
            raise export_corrupt()


def attempt_trace_view(attempt) -> AttemptTrace:
    return AttemptTrace(
        attempt_id=attempt.id,
        prompt=attempt.redacted_prompt,
        raw_response=attempt.redacted_response,
        parameters=attempt.parameters,
        input_versions=attempt.input_versions,
        stop_reason=attempt.stop_reason,
        redaction_version=attempt.redaction_version,
    )


def verified_attempt_trace(attempt, *, secrets) -> AttemptTrace:
    problem = DomainError(
        "trace_unverified", "Редактирование секретов в записи попытки не подтверждено."
    )
    if attempt.redaction_version != SUPPORTED_REDACTION:
        raise problem
    try:
        trace = attempt_trace_view(attempt).model_dump(mode="json")
        return AttemptTrace.model_validate(_safe_value(trace, secrets))
    except (DomainError, ValueError, RecursionError):
        raise problem from None


def _trace_document(attempt, secrets):
    if not attempt.trace_available:
        return {"attempt_id": attempt.id, "status": "unavailable"}
    if attempt.redaction_version != SUPPORTED_REDACTION:
        return {"attempt_id": attempt.id, "status": "unverified"}
    trace = attempt_trace_view(attempt)
    return {"attempt_id": attempt.id, "status": "included", "trace": _safe_document(trace, secrets)}


def archive_run(snapshot, events, artifacts, attempts, event_adapter, *, secrets):
    buffer = io.BytesIO()
    files = {}
    total = 0
    known_secrets = tuple(secret.encode("utf-8") for secret in secrets if secret)
    manifest = {
        "format": "codehead-run-export",
        "schema_version": 1,
        "run_id": snapshot.run.id,
        "project_id": snapshot.project.id,
        "run_status": snapshot.run.status,
        "last_event_seq": snapshot.last_event_seq,
        "files": files,
        "artifacts": [],
    }
    with ZipFile(buffer, "w") as archive:

        def write(path, content, *, list_in_manifest=True):
            nonlocal total
            total += len(content)
            _check_size(total)
            path_bytes = path.encode("utf-8")
            if any(secret in path_bytes or secret in content for secret in known_secrets):
                raise _redaction_conflict()
            archive.writestr(ZipInfo(path), content)
            if list_in_manifest:
                files[path] = {
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "byte_size": len(content),
                }

        write("snapshot.json", _json_bytes(_safe_document(snapshot, secrets)))
        write(
            "events.jsonl",
            _json_lines(_event_documents(snapshot, events, event_adapter, secrets)),
        )
        write(
            "traces.jsonl", _json_lines(_trace_document(attempt, secrets) for attempt in attempts)
        )

        for artifact in artifacts:
            if str(UUID(artifact.id)) != artifact.id or not HASH_PATTERN.fullmatch(
                artifact.content_hash
            ):
                raise export_corrupt()
            content = verified_artifact_bytes(artifact)
            path = None
            if content is None:
                status, reason = "unavailable", "content_unavailable"
            elif _safe_text(artifact.content_text, secrets) != artifact.content_text:
                status, reason = "withheld", "redaction_required"
            else:
                status, reason = "included", None
                path = f"artifacts/{artifact.id}.bin"
                write(path, content)
            manifest["artifacts"].append(
                {
                    "artifact_id": artifact.id,
                    "version": artifact.version,
                    "content_hash": artifact.content_hash,
                    "byte_size": artifact.byte_size,
                    "media_type": _safe_text(artifact.media_type, secrets)
                    if artifact.media_type
                    else None,
                    "path": path,
                    "status": status,
                    "reason": reason,
                }
            )
        write("manifest.json", _json_bytes(manifest), list_in_manifest=False)
    return buffer.getvalue()
