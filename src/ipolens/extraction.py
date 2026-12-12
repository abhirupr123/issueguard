"""Persist cited fields and open a conflict when sources disagree.

Rows are inserted. A conflict does not overwrite the value: the original row
stays, `is_current` flips off, and a new row points at it with status
`conflict`. An unverified quote is stored and is never treated as accepted.
"""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ipolens.anchor import extract_anchor_table
from ipolens.audit import record_audit
from ipolens.citations import citation_matches
from ipolens.config import Settings
from ipolens.domain import hierarchy_names, suggest_candidate
from ipolens.errors import PermanentJobError
from ipolens.exceptions_flow import supersede_conflicts, supersede_missing_fields
from ipolens.extractors import (
    Candidate,
    PageText,
    candidates_from_proposals,
    extract_regex,
    extract_tables,
)
from ipolens.field_schema import (
    FIELD_SPECS,
    NUMERIC_KINDS,
    SCHEMA_VERSION,
    SPECS_BY_NAME,
    fact_key,
    texts_agree,
    values_agree,
)
from ipolens.jobs import enqueue_followup
from ipolens.llm import build_llm
from ipolens.models import (
    Document,
    ExceptionReport,
    ExtractedField,
    ExtractionRun,
    Job,
    Page,
    utcnow,
)
from ipolens.outbox import emit_outbox
from ipolens.routing import collect_proposals


def extract_candidates(
    pages: list[PageText], settings: Settings
) -> tuple[list[Candidate], int, int, str | None]:
    # Deterministic extractors always see every page. Length is not a limit.
    found = extract_regex(pages)
    found.extend(extract_tables(pages))
    found.extend(extract_anchor_table(pages))
    found_names = {item.field_name for item in found}
    missing = [spec for spec in SPECS_BY_NAME.values() if spec.repeating or spec.name not in found_names]
    provider = build_llm(
        settings.llm_provider,
        bedrock_region=settings.bedrock_region,
        bedrock_model_id=settings.bedrock_model_id,
        gemini_model=settings.gemini_model,
        gemini_api_key=settings.gemini_api_key,
    )
    rejected = 0
    skipped = 0
    provider_name = None
    if provider is not None:
        provider_name = provider.name
        proposals, skipped = collect_proposals(provider, pages, missing, settings.llm_prompt_token_budget)
        llm_rows, rejected = candidates_from_proposals(pages, proposals)
        for row in llm_rows:
            found.append(
                Candidate(
                    field_name=row.field_name,
                    period=row.period,
                    entity_label=row.entity_label,
                    value_text=row.value_text,
                    value_numeric=row.value_numeric,
                    canonical_unit=row.canonical_unit,
                    stated_scale=row.stated_scale,
                    page_number=row.page_number,
                    span_start=row.span_start,
                    span_end=row.span_end,
                    quote=row.quote,
                    method=row.method,
                    confidence=row.confidence,
                    llm_provider=provider.name,
                )
            )
    return found, rejected, skipped, provider_name


def judgment(page_text: str, candidate: Candidate) -> str:
    spec = SPECS_BY_NAME.get(candidate.field_name)
    if spec is None:
        return "unverified"
    if not citation_matches(page_text, candidate.span_start, candidate.span_end, candidate.quote):
        return "unverified"
    if spec.kind in NUMERIC_KINDS and candidate.value_numeric is None:
        return "unverified"
    return "valid"


def handle_extract_fields(session: Session, job: Job, settings: Settings, store: object) -> None:
    del store
    if job.document_id is None:
        raise PermanentJobError("extract job has no document")
    schema_version = str((job.payload or {}).get("schema_version") or SCHEMA_VERSION)
    if schema_version != SCHEMA_VERSION:
        raise PermanentJobError(f"unsupported schema version: {schema_version}")
    document = session.get(Document, job.document_id)
    if document is None:
        raise PermanentJobError("document missing")
    if not document.usable_as_evidence:
        raise PermanentJobError("document is not evidence")
    if document.ingestion_status != "parsed":
        raise PermanentJobError("document is not parsed")
    existing = session.scalar(
        select(ExtractionRun).where(
            ExtractionRun.deal_id == document.deal_id,
            ExtractionRun.document_sha256 == document.sha256,
            ExtractionRun.schema_version == schema_version,
        )
    )
    if existing is not None:
        record_audit(
            session,
            action="extraction.idempotent_replay",
            entity_type="extraction_run",
            entity_id=existing.id,
            deal_id=document.deal_id,
            actor_type="system",
            after={
                "document_sha256": document.sha256,
                "schema_version": schema_version,
                "extraction_run_id": str(existing.id),
            },
            request_id=job.request_id,
        )
        job.payload = {**(job.payload or {}), "idempotent_replay": True, "schema_version": schema_version}
        session.flush()
        _enqueue_calculate(session, job, settings, schema_version)
        return

    pages = list(
        session.scalars(select(Page).where(Page.document_id == document.id).order_by(Page.page_number)).all()
    )
    page_text = [PageText(page.page_number, page.text) for page in pages]
    candidates, rejected, skipped, provider_name = extract_candidates(page_text, settings)
    by_number = {page.page_number: page for page in pages}
    now = utcnow()
    written = 0
    verified = 0
    for candidate in candidates:
        page = by_number.get(candidate.page_number)
        if page is None:
            continue
        status = judgment(page.text, candidate)
        if status == "valid":
            verified += 1
        session.add(_field_row(document, page, candidate, status, schema_version, now))
        written += 1
    session.flush()
    conflicts = apply_conflicts(
        session, document.deal_id, schema_version, now, hierarchy=settings.source_hierarchy
    )
    missing = note_missing_fields(session, document, schema_version, now)
    supersede_missing_fields(
        session,
        deal_id=document.deal_id,
        schema_version=schema_version,
        now=now,
        request_id=job.request_id,
    )
    supersede_conflicts(
        session,
        deal_id=document.deal_id,
        now=now,
        request_id=job.request_id,
    )
    run = ExtractionRun(
        deal_id=document.deal_id,
        document_id=document.id,
        document_sha256=document.sha256,
        schema_version=schema_version,
        status="succeeded",
        job_id=job.id,
        field_count=written,
        conflict_count=len(conflicts),
        created_at=now,
    )
    session.add(run)
    session.flush()
    record_audit(
        session,
        action="extraction.completed",
        entity_type="extraction_run",
        entity_id=run.id,
        deal_id=document.deal_id,
        actor_type="system",
        after={
            "document_id": str(document.id),
            "document_sha256": document.sha256,
            "schema_version": schema_version,
            "field_count": written,
            "verified_count": verified,
            "llm_rejected": rejected,
            "llm_windows_skipped": skipped,
            "llm_provider": provider_name,
            "conflict_count": len(conflicts),
            "missing_fields": [item.details["field_name"] for item in missing],
        },
        request_id=job.request_id,
        occurred_at=now,
    )
    emit_outbox(
        session,
        aggregate_type="extraction_run",
        aggregate_id=run.id,
        event_type="extraction.completed",
        payload={
            "deal_id": str(document.deal_id),
            "document_id": str(document.id),
            "extraction_run_id": str(run.id),
            "document_sha256": document.sha256,
            "schema_version": schema_version,
            "field_count": written,
        },
        idempotency_key=f"extraction.completed:{run.id}",
        occurred_at=now,
    )
    for opened in [*conflicts, *missing]:
        record_audit(
            session,
            action="exception.opened",
            entity_type="exception",
            entity_id=opened.id,
            deal_id=document.deal_id,
            actor_type="system",
            after={"kind": opened.kind, "summary": opened.summary, "details": opened.details},
            request_id=job.request_id,
            occurred_at=now,
        )
    job.payload = {
        **(job.payload or {}),
        "schema_version": schema_version,
        "field_count": written,
        "conflict_count": len(conflicts),
        "missing_fields": [item.details["field_name"] for item in missing],
        "llm_windows_skipped": skipped,
    }
    _enqueue_calculate(session, job, settings, schema_version)
    session.flush()


def note_missing_fields(
    session: Session,
    document: Document,
    schema_version: str,
    now: datetime,
) -> list[ExceptionReport]:
    """A schema field with no current row is missing. The calculation stays blocked.

    An open missing_field for the same name is not opened again. When a later
    document supplies the value, the open row is marked superseded. It is not
    deleted, and it is not resolved: resolution still names a person.
    """
    present = set(
        session.scalars(
            select(ExtractedField.field_name).where(
                ExtractedField.deal_id == document.deal_id,
                ExtractedField.schema_version == schema_version,
                ExtractedField.is_current.is_(True),
            )
        ).all()
    )
    already = {
        item.details.get("field_name")
        for item in session.scalars(
            select(ExceptionReport).where(
                ExceptionReport.deal_id == document.deal_id,
                ExceptionReport.kind == "missing_field",
                ExceptionReport.status == "open",
            )
        ).all()
        if item.details.get("schema_version") == schema_version
    }
    opened: list[ExceptionReport] = []
    for spec in FIELD_SPECS:
        if not spec.required or spec.name in present or spec.name in already:
            continue
        row = ExceptionReport(
            deal_id=document.deal_id,
            kind="missing_field",
            severity="critical" if spec.kind in NUMERIC_KINDS else "non_critical",
            status="open",
            summary=f"{spec.name} was not found in the offer documents",
            details={"field_name": spec.name, "schema_version": schema_version, "reason": "missing"},
            related_document_id=document.id,
            created_at=now,
        )
        session.add(row)
        opened.append(row)
    if opened:
        session.flush()
    return opened


def apply_conflicts(
    session: Session,
    deal_id: uuid.UUID,
    schema_version: str,
    now: datetime,
    hierarchy: str | None = None,
) -> list[ExceptionReport]:
    rows = list(
        session.scalars(
            select(ExtractedField).where(
                ExtractedField.deal_id == deal_id,
                ExtractedField.schema_version == schema_version,
                ExtractedField.is_current.is_(True),
                ExtractedField.validation_status.in_(("valid", "conflict")),
            )
        ).all()
    )
    grouped: dict[str, list[ExtractedField]] = {}
    for row in rows:
        grouped.setdefault(fact_key(row.field_name, row.period, row.entity_label), []).append(row)
    documents = {
        document.id: document
        for document in session.scalars(select(Document).where(Document.deal_id == deal_id)).all()
    }
    opened: list[ExceptionReport] = []
    for key, group in grouped.items():
        if len(group) < 2 or _group_agrees(group):
            continue
        current: list[ExtractedField] = []
        for row in group:
            if row.validation_status == "valid":
                current.append(_supersede_conflict(session, row, now))
            else:
                current.append(row)
        exception = _open_conflict(session, deal_id, key, current, documents, now, hierarchy)
        if exception is not None:
            opened.append(exception)
    return opened


def _group_agrees(group: list[ExtractedField]) -> bool:
    spec = SPECS_BY_NAME.get(group[0].field_name)
    if spec is None:
        return False
    if spec.kind in NUMERIC_KINDS:
        numbers = [row.value_numeric for row in group]
        if any(number is None for number in numbers):
            return False
        first = numbers[0]
        assert first is not None
        return all(values_agree(spec.kind, first, other) for other in numbers if other is not None)
    texts = [row.value_text or "" for row in group]
    return all(texts_agree(texts[0], other) for other in texts)


def _supersede_conflict(session: Session, old: ExtractedField, now: datetime) -> ExtractedField:
    old.is_current = False
    successor = _copy_field(old, now)
    successor.validation_status = "conflict"
    successor.is_current = True
    successor.supersedes_field_id = old.id
    successor.correction_reason = "sources disagree beyond tolerance"
    session.add(successor)
    session.flush()
    return successor


def _copy_field(old: ExtractedField, now: datetime) -> ExtractedField:
    return ExtractedField(
        deal_id=old.deal_id,
        document_id=old.document_id,
        page_id=old.page_id,
        field_name=old.field_name,
        value_text=old.value_text,
        value_numeric=old.value_numeric,
        unit=old.unit,
        period=old.period,
        confidence=old.confidence,
        validation_status=old.validation_status,
        citation_page_number=old.citation_page_number,
        citation_section=old.citation_section,
        citation_bbox=old.citation_bbox,
        span_start=old.span_start,
        span_end=old.span_end,
        citation_excerpt=old.citation_excerpt,
        extractor=old.extractor,
        llm_provider=old.llm_provider,
        is_current=old.is_current,
        schema_version=old.schema_version,
        stated_scale=old.stated_scale,
        canonical_unit=old.canonical_unit,
        extraction_method=old.extraction_method,
        entity_label=old.entity_label,
        created_at=now,
    )


def _open_conflict(
    session: Session,
    deal_id: uuid.UUID,
    key: str,
    rows: list[ExtractedField],
    documents: dict[uuid.UUID, Document],
    now: datetime,
    hierarchy: str | None = None,
) -> ExceptionReport | None:
    candidate_ids = sorted(str(row.id) for row in rows)
    existing = session.scalars(
        select(ExceptionReport).where(
            ExceptionReport.deal_id == deal_id,
            ExceptionReport.kind == "conflict",
            ExceptionReport.status == "open",
        )
    ).all()
    for item in existing:
        if (
            item.details.get("field_key") == key
            and sorted(item.details.get("candidate_ids", [])) == candidate_ids
        ):
            return None
    spec = SPECS_BY_NAME.get(rows[0].field_name)
    severity = "critical" if spec is not None and spec.kind in NUMERIC_KINDS else "non_critical"
    candidates = []
    for row in rows:
        document = documents.get(row.document_id)
        candidates.append(
            {
                "field_id": str(row.id),
                "document_id": str(row.document_id),
                "document_type": None if document is None else document.document_type,
                "source_rank": None if document is None else document.source_rank,
                "value_numeric": None if row.value_numeric is None else format(row.value_numeric, "f"),
                "value_text": row.value_text,
                "page_number": row.citation_page_number,
            }
        )
    suggestion = suggest_candidate(candidates, hierarchy)
    opened = ExceptionReport(
        deal_id=deal_id,
        kind="conflict",
        severity=severity,
        status="open",
        summary=f"{rows[0].field_name} disagrees across cited sources",
        details={
            "dedup_key": f"conflict:{key}:{','.join(candidate_ids)}",
            "field_key": key,
            "field_name": rows[0].field_name,
            "period": rows[0].period,
            "entity_label": rows[0].entity_label,
            "schema_version": rows[0].schema_version,
            "candidate_ids": candidate_ids,
            "candidates": candidates,
            "source_hierarchy": list(hierarchy_names(hierarchy)),
            "suggestion": None
            if suggestion is None
            else {
                "field_id": suggestion.get("field_id"),
                "document_type": suggestion.get("document_type"),
                "source_rank": suggestion.get("source_rank"),
                "applied": False,
            },
        },
        related_document_id=rows[0].document_id,
        related_field_id=rows[0].id,
        created_at=now,
    )
    session.add(opened)
    session.flush()
    return opened


def _field_row(
    document: Document,
    page: Page,
    candidate: Candidate,
    status: str,
    schema_version: str,
    now: datetime,
) -> ExtractedField:
    return ExtractedField(
        deal_id=document.deal_id,
        document_id=document.id,
        page_id=page.id,
        field_name=candidate.field_name,
        value_text=candidate.value_text,
        value_numeric=candidate.value_numeric,
        unit=candidate.canonical_unit,
        period=candidate.period,
        confidence=candidate.confidence,
        validation_status=status,
        citation_page_number=page.page_number,
        span_start=candidate.span_start,
        span_end=candidate.span_end,
        citation_excerpt=candidate.quote,
        extractor="llm" if candidate.method == "llm" else "rule",
        llm_provider=candidate.llm_provider if candidate.method == "llm" else None,
        is_current=True,
        schema_version=schema_version,
        stated_scale=candidate.stated_scale,
        canonical_unit=candidate.canonical_unit,
        extraction_method=candidate.method,
        entity_label=candidate.entity_label,
        created_at=now,
    )


def _enqueue_calculate(session: Session, job: Job, settings: Settings, schema_version: str) -> None:
    enqueue_followup(
        session,
        deal_id=job.deal_id,
        document_id=None,
        kind="calculate",
        payload={"schema_version": schema_version, "engine_version": "1"},
        settings=settings,
        now=utcnow(),
        request_id=job.request_id,
    )
