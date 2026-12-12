"""HTTP API. Routes check the caller and shape the payload. Rules live in services."""

import logging
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from ipolens.auth import authenticate, require_roles
from ipolens.config import Settings
from ipolens.db import get_db
from ipolens.deals import create_deal
from ipolens.domain import (
    CONFIDENTIALITY_LEVELS,
    DOCUMENT_TYPES,
    EXTRACTABLE_DOCUMENT_TYPES,
    TIMESTAMP_REQUIRED_TYPES,
)
from ipolens.engine import ENGINE_VERSION
from ipolens.errors import BadRequest, Conflict, NotFound, PayloadTooLarge, UnsupportedMedia
from ipolens.field_schema import SCHEMA_VERSION
from ipolens.ingestion import ingest_document
from ipolens.jobs import admits, enqueue_followup, queue_depth, retry_failed_job
from ipolens.models import (
    AuditEvent,
    Calculation,
    CalculationInput,
    Deal,
    Document,
    ExceptionReport,
    ExtractedField,
    ExtractionRun,
    Job,
    Page,
    User,
    utcnow,
)
from ipolens.policies import load_sample_policy
from ipolens.schemas import (
    AuditEventOut,
    AuditList,
    CalculationInputOut,
    CalculationOut,
    DealCreate,
    DealOut,
    DocumentOut,
    EnqueueOut,
    ExceptionOut,
    FieldOut,
    IngestResponse,
    JobOut,
    PageList,
    PageOut,
    PolicyPackOut,
    PolicyRuleOut,
)
from ipolens.storage import ObjectStore

logger = logging.getLogger(__name__)

router = APIRouter()

Db = Annotated[Session, Depends(get_db)]


def get_current_user(request: Request, session: Db) -> User:
    settings: Settings = request.app.state.settings
    return authenticate(session, request, settings)


Reader = Annotated[User, Depends(get_current_user)]


def _writer(user: Reader) -> User:
    return require_roles("analyst")(user)


Writer = Annotated[User, Depends(_writer)]


_TABULAR_TYPES = frozenset({"anchor", "public_snapshot", "exchange_snapshot"})
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def read_bounded(upload: UploadFile, limit: int, *, allow_tabular: bool = False) -> tuple[bytes, str]:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = upload.file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise PayloadTooLarge(f"file exceeds {limit} bytes")
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise BadRequest("file is empty")
    if data.startswith(b"%PDF"):
        return data, "application/pdf"
    if allow_tabular and data[:2] == b"PK":
        return data, _XLSX
    if allow_tabular:
        try:
            data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise UnsupportedMedia("this document type accepts PDF, CSV, or XLSX") from exc
        return data, "text/csv"
    raise UnsupportedMedia("only PDF files are accepted")


def _filename(upload: UploadFile) -> str:
    raw = (upload.filename or "upload.pdf").replace("\x00", "")
    name = Path(raw).name
    if not name or name in {".", ".."}:
        name = "upload.pdf"
    return name[:255]


def _optional(value: str | None, *, limit: int) -> str | None:
    if value is None:
        return None
    text_value = value.strip()
    if not text_value:
        return None
    if len(text_value) > limit:
        raise BadRequest(f"value exceeds {limit} characters")
    return text_value


def _captured(
    source_retrieved_at: str | None, captured_at: str | None, document_type: str
) -> datetime | None:
    left = (source_retrieved_at or "").strip()
    right = (captured_at or "").strip()
    if left and right and left != right:
        raise BadRequest("source_retrieved_at and captured_at differ")
    return _retrieved_at(left or right or None, document_type)


def _retrieved_at(value: str | None, document_type: str) -> datetime | None:
    text_value = (value or "").strip()
    if document_type in TIMESTAMP_REQUIRED_TYPES and not text_value:
        raise BadRequest(f"{document_type} requires source_retrieved_at")
    if not text_value:
        return None
    try:
        parsed = datetime.fromisoformat(text_value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BadRequest("source_retrieved_at must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _version_date(value: str | None) -> date | None:
    text_value = (value or "").strip()
    if not text_value:
        return None
    try:
        return date.fromisoformat(text_value)
    except ValueError as exc:
        raise BadRequest("version_date must be YYYY-MM-DD") from exc


def _clamp(limit: int, offset: int) -> tuple[int, int]:
    if limit < 1 or limit > 200:
        raise BadRequest("limit must be between 1 and 200")
    if offset < 0:
        raise BadRequest("offset must be zero or greater")
    return limit, offset


def _deal_or_404(session: Session, deal_id: UUID) -> Deal:
    deal = session.get(Deal, deal_id)
    if deal is None:
        raise NotFound("deal not found")
    return deal


@router.get("/health")
def health() -> dict[str, str]:
    from ipolens import __version__

    return {"status": "ok", "service": "ipolens", "version": __version__}


@router.get("/ready")
def ready(request: Request, session: Db) -> JSONResponse:
    try:
        session.execute(text("SELECT 1"))
        depth = queue_depth(session)
    except Exception:
        logger.exception("readiness check failed")
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "database": "unavailable"},
        )
    return JSONResponse(
        content={
            "status": "ready",
            "database": "ok",
            "queue": depth,
            "env": request.app.state.settings.env,
        }
    )


@router.post("/v1/deals", response_model=DealOut, status_code=201)
def post_deal(body: DealCreate, request: Request, user: Writer, session: Db) -> Deal:
    return create_deal(
        session,
        user=user,
        name=body.name,
        issuer_name=body.issuer_name,
        issue_type=body.issue_type,
        confidentiality=body.confidentiality,
        reference_code=body.reference_code,
        request_id=request.state.request_id,
    )


@router.get("/v1/deals", response_model=list[DealOut])
def list_deals(user: Reader, session: Db, limit: int = 50, offset: int = 0) -> list[Deal]:
    del user
    limit, offset = _clamp(limit, offset)
    return list(
        session.scalars(select(Deal).order_by(Deal.created_at.desc()).limit(limit).offset(offset)).all()
    )


@router.get("/v1/deals/{deal_id}", response_model=DealOut)
def get_deal(deal_id: UUID, user: Reader, session: Db) -> Deal:
    del user
    return _deal_or_404(session, deal_id)


@router.post("/v1/deals/{deal_id}/documents", response_model=IngestResponse)
def post_document(
    deal_id: UUID,
    request: Request,
    user: Writer,
    session: Db,
    file: UploadFile = File(...),
    document_type: str = Form(...),
    confidentiality: str | None = Form(None),
    source_owner: str | None = Form(None),
    source_retrieved_at: str | None = Form(None),
    captured_at: str | None = Form(None),
    version_date: str | None = Form(None),
) -> object:
    deal = _deal_or_404(session, deal_id)
    if document_type not in DOCUMENT_TYPES:
        allowed = ", ".join(DOCUMENT_TYPES)
        raise BadRequest(f"document_type must be one of: {allowed}")
    chosen_confidentiality = (confidentiality or "").strip() or deal.confidentiality
    if chosen_confidentiality not in CONFIDENTIALITY_LEVELS:
        raise BadRequest("confidentiality is not recognised")
    settings: Settings = request.app.state.settings
    store: ObjectStore = request.app.state.store
    data, content_type = read_bounded(
        file,
        settings.max_upload_bytes,
        allow_tabular=document_type in _TABULAR_TYPES,
    )
    result = ingest_document(
        session,
        deal=deal,
        user=user,
        filename=_filename(file),
        data=data,
        content_type=content_type,
        document_type=document_type,
        confidentiality=chosen_confidentiality,
        source_owner=_optional(source_owner, limit=200),
        source_retrieved_at=_captured(source_retrieved_at, captured_at, document_type),
        version_date=_version_date(version_date),
        settings=settings,
        store=store,
        request_id=request.state.request_id,
    )
    body = IngestResponse(
        document=DocumentOut.model_validate(result.document),
        job=JobOut.model_validate(result.job) if result.job is not None else None,
        idempotent_replay=result.idempotent_replay,
    )
    status = 200 if result.idempotent_replay else 201
    return JSONResponse(status_code=status, content=body.model_dump(mode="json"))


@router.get("/v1/deals/{deal_id}/documents", response_model=list[DocumentOut])
def list_documents(deal_id: UUID, user: Reader, session: Db) -> list[Document]:
    del user
    _deal_or_404(session, deal_id)
    return list(
        session.scalars(
            select(Document)
            .where(Document.deal_id == deal_id)
            .order_by(Document.document_type, Document.version)
        ).all()
    )


@router.get("/v1/documents/{document_id}", response_model=DocumentOut)
def get_document(document_id: UUID, user: Reader, session: Db) -> Document:
    del user
    document = session.get(Document, document_id)
    if document is None:
        raise NotFound("document not found")
    return document


@router.get("/v1/documents/{document_id}/pages", response_model=PageList)
def get_pages(document_id: UUID, user: Reader, session: Db) -> PageList:
    del user
    document = session.get(Document, document_id)
    if document is None:
        raise NotFound("document not found")
    pages = session.scalars(
        select(Page).where(Page.document_id == document.id).order_by(Page.page_number)
    ).all()
    return PageList(
        document_id=document.id,
        pages=[PageOut.model_validate(page) for page in pages],
    )


@router.get("/v1/jobs/{job_id}", response_model=JobOut)
def get_job(job_id: UUID, user: Reader, session: Db) -> Job:
    del user
    job = session.get(Job, job_id)
    if job is None:
        raise NotFound("job not found")
    return job


@router.post("/v1/jobs/{job_id}/retry", response_model=JobOut)
@admits
def post_retry(job_id: UUID, request: Request, user: Writer, session: Db) -> Job:
    return retry_failed_job(
        session,
        job_id,
        user=user,
        now=utcnow(),
        request_id=request.state.request_id,
        settings=request.app.state.settings,
    )


@router.get("/v1/deals/{deal_id}/audit-events", response_model=AuditList)
def get_audit(
    deal_id: UUID,
    user: Reader,
    session: Db,
    limit: int = 100,
    offset: int = 0,
) -> AuditList:
    del user
    _deal_or_404(session, deal_id)
    limit, offset = _clamp(limit, offset)
    events = session.scalars(
        select(AuditEvent)
        .where(AuditEvent.deal_id == deal_id)
        .order_by(AuditEvent.seq)
        .limit(limit)
        .offset(offset)
    ).all()
    return AuditList(
        deal_id=deal_id,
        events=[AuditEventOut.model_validate(event) for event in events],
    )


def _calculation_out(session: Session, calculation: Calculation) -> CalculationOut:
    links = session.scalars(
        select(CalculationInput)
        .where(CalculationInput.calculation_id == calculation.id)
        .order_by(CalculationInput.role, CalculationInput.field_id)
    ).all()
    body = CalculationOut.model_validate(calculation, from_attributes=True)
    return body.model_copy(
        update={
            "input_fields": [CalculationInputOut(field_id=link.field_id, role=link.role) for link in links]
        }
    )


@router.get("/v1/deals/{deal_id}/fields", response_model=list[FieldOut])
def list_fields(
    deal_id: UUID,
    user: Reader,
    session: Db,
    current_only: bool = True,
) -> list[ExtractedField]:
    del user
    _deal_or_404(session, deal_id)
    query = select(ExtractedField).where(ExtractedField.deal_id == deal_id)
    if current_only:
        query = query.where(ExtractedField.is_current.is_(True))
    return list(
        session.scalars(
            query.order_by(ExtractedField.field_name, ExtractedField.period, ExtractedField.created_at)
        ).all()
    )


@router.get("/v1/deals/{deal_id}/fields/{field_id}", response_model=FieldOut)
def get_field(deal_id: UUID, field_id: UUID, user: Reader, session: Db) -> ExtractedField:
    del user
    field = session.get(ExtractedField, field_id)
    if field is None or field.deal_id != deal_id:
        raise NotFound("field not found")
    return field


@router.get("/v1/deals/{deal_id}/calculations", response_model=list[CalculationOut])
def list_calculations(
    deal_id: UUID,
    user: Reader,
    session: Db,
    current_only: bool = True,
) -> list[CalculationOut]:
    del user
    _deal_or_404(session, deal_id)
    query = select(Calculation).where(Calculation.deal_id == deal_id)
    if current_only:
        query = query.where(Calculation.is_current.is_(True))
    rows = session.scalars(query.order_by(Calculation.formula_id, Calculation.period)).all()
    return [_calculation_out(session, row) for row in rows]


@router.get("/v1/deals/{deal_id}/calculations/{calculation_id}", response_model=CalculationOut)
def get_calculation(deal_id: UUID, calculation_id: UUID, user: Reader, session: Db) -> CalculationOut:
    del user
    calculation = session.get(Calculation, calculation_id)
    if calculation is None or calculation.deal_id != deal_id:
        raise NotFound("calculation not found")
    return _calculation_out(session, calculation)


@router.get("/v1/deals/{deal_id}/exceptions", response_model=list[ExceptionOut])
def list_exceptions(deal_id: UUID, user: Reader, session: Db) -> list[ExceptionReport]:
    del user
    _deal_or_404(session, deal_id)
    return list(
        session.scalars(
            select(ExceptionReport)
            .where(ExceptionReport.deal_id == deal_id)
            .order_by(ExceptionReport.created_at)
        ).all()
    )


@router.post("/v1/deals/{deal_id}/documents/{document_id}/extract")
@admits
def post_extract(
    deal_id: UUID,
    document_id: UUID,
    request: Request,
    user: Writer,
    session: Db,
) -> JSONResponse:
    del user
    _deal_or_404(session, deal_id)
    document = session.get(Document, document_id)
    if document is None or document.deal_id != deal_id:
        raise NotFound("document not found")
    if document.document_type not in EXTRACTABLE_DOCUMENT_TYPES or not document.usable_as_evidence:
        raise BadRequest("document type is not extracted")
    if document.ingestion_status != "parsed":
        raise Conflict("document is not parsed")
    existing_run = session.scalar(
        select(ExtractionRun).where(
            ExtractionRun.deal_id == deal_id,
            ExtractionRun.document_sha256 == document.sha256,
            ExtractionRun.schema_version == SCHEMA_VERSION,
        )
    )
    if existing_run is not None and existing_run.job_id is not None:
        job = session.get(Job, existing_run.job_id)
        if job is not None:
            body = EnqueueOut(job=JobOut.model_validate(job), idempotent_replay=True)
            return JSONResponse(status_code=200, content=body.model_dump(mode="json"))
    settings: Settings = request.app.state.settings
    job = enqueue_followup(
        session,
        deal_id=deal_id,
        document_id=document.id,
        kind="extract_fields",
        payload={"document_id": str(document.id), "schema_version": SCHEMA_VERSION},
        settings=settings,
        now=utcnow(),
        request_id=request.state.request_id,
    )
    replay = job is None
    if job is None:
        job = session.scalar(
            select(Job).where(
                Job.deal_id == deal_id,
                Job.document_id == document.id,
                Job.kind == "extract_fields",
                Job.status == "queued",
            )
        )
    if job is None:
        raise Conflict("extract job could not be queued")
    session.commit()
    body = EnqueueOut(job=JobOut.model_validate(job), idempotent_replay=replay)
    return JSONResponse(status_code=200 if replay else 202, content=body.model_dump(mode="json"))


@router.post("/v1/deals/{deal_id}/calculations")
@admits
def post_calculate(deal_id: UUID, request: Request, user: Writer, session: Db) -> JSONResponse:
    del user
    _deal_or_404(session, deal_id)
    settings: Settings = request.app.state.settings
    job = enqueue_followup(
        session,
        deal_id=deal_id,
        document_id=None,
        kind="calculate",
        payload={"schema_version": SCHEMA_VERSION, "engine_version": ENGINE_VERSION},
        settings=settings,
        now=utcnow(),
        request_id=request.state.request_id,
    )
    replay = job is None
    if job is None:
        job = session.scalar(
            select(Job).where(
                Job.deal_id == deal_id,
                Job.kind == "calculate",
                Job.document_id.is_(None),
                Job.status == "queued",
            )
        )
    if job is None:
        raise Conflict("calculate job could not be queued")
    session.commit()
    body = EnqueueOut(job=JobOut.model_validate(job), idempotent_replay=replay)
    return JSONResponse(status_code=200 if replay else 202, content=body.model_dump(mode="json"))


@router.get("/v1/policy-packs/sample-institutional", response_model=PolicyPackOut)
def get_sample_policy(user: Reader) -> PolicyPackOut:
    del user
    pack = load_sample_policy()
    return PolicyPackOut(
        code=pack.code,
        name=pack.name,
        version=pack.version,
        description=pack.description,
        evaluated=True,
        confirmed=pack.confirmed,
        rules=[
            PolicyRuleOut(
                id=rule.id,
                title=rule.title,
                description=rule.description,
                metric=rule.metric,
                comparator=rule.comparator,
                threshold=rule.threshold,
                unit=rule.unit,
                outlook=rule.outlook,
                clause=rule.clause,
                clause_text=rule.clause_text,
                applicability=rule.applicability,
            )
            for rule in pack.rules
        ],
    )
