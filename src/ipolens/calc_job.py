"""Run the formula engine for one deal and store every result.

The engine sees field rows, never a model. A missing, unverified, or
conflicting input becomes a blocked result with a reason. Recomputing flips
`is_current` on the previous rows and inserts new ones, so the old number
stays in the table. The same inputs do not insert a second set.
"""

import hashlib
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from ipolens.audit import record_audit
from ipolens.engine import ENGINE_VERSION, Fact, run_engine
from ipolens.errors import PermanentJobError
from ipolens.field_schema import (
    NUMERIC_KINDS,
    SCHEMA_VERSION,
    SPECS_BY_NAME,
    fact_key,
    texts_agree,
    values_agree,
)
from ipolens.models import (
    Calculation,
    CalculationInput,
    CalculationRun,
    Document,
    ExtractedField,
    Job,
    utcnow,
)


def handle_calculate(session: Session, job: Job, settings: object, store: object) -> None:
    del settings, store
    schema_version = str((job.payload or {}).get("schema_version") or SCHEMA_VERSION)
    if schema_version != SCHEMA_VERSION:
        raise PermanentJobError(f"unsupported schema version: {schema_version}")
    fields = list(
        session.scalars(
            select(ExtractedField).where(
                ExtractedField.deal_id == job.deal_id,
                ExtractedField.schema_version == schema_version,
                ExtractedField.is_current.is_(True),
            )
        ).all()
    )
    digest = fingerprint(fields)
    existing = session.scalar(
        select(CalculationRun).where(
            CalculationRun.deal_id == job.deal_id,
            CalculationRun.engine_version == ENGINE_VERSION,
            CalculationRun.schema_version == schema_version,
            CalculationRun.input_fingerprint == digest,
        )
    )
    if existing is not None:
        record_audit(
            session,
            action="calculation.idempotent_replay",
            entity_type="calculation_run",
            entity_id=existing.id,
            deal_id=job.deal_id,
            actor_type="system",
            after={"input_fingerprint": digest, "engine_version": ENGINE_VERSION},
            request_id=job.request_id,
        )
        job.payload = {**(job.payload or {}), "idempotent_replay": True, "input_fingerprint": digest}
        session.flush()
        return

    documents = {
        document.id: document
        for document in session.scalars(select(Document).where(Document.deal_id == job.deal_id)).all()
    }
    facts = resolve_facts(fields, documents)
    results = run_engine(facts)
    previous = session.scalars(
        select(Calculation).where(Calculation.deal_id == job.deal_id, Calculation.is_current.is_(True))
    ).all()
    for row in previous:
        row.is_current = False
    session.flush()
    now = utcnow()
    blocked = 0
    for result in results:
        if result.exception_status == "none" and result.result is None:
            raise PermanentJobError(f"{result.formula_id} succeeded without a number")
        if result.exception_status != "none":
            blocked += 1
        calculation = Calculation(
            deal_id=job.deal_id,
            metric=result.metric,
            result_numeric=result.result,
            result_text=format(result.result, "f") if result.result is not None else result.reason,
            formula=result.expression,
            formula_id=result.formula_id,
            formula_version=result.formula_version,
            inputs=result.inputs,
            unit=result.unit,
            period=result.period,
            exception_status=result.exception_status,
            blocked_reason=None if result.exception_status == "none" else result.reason,
            engine_version=ENGINE_VERSION,
            is_current=True,
            created_at=now,
        )
        session.add(calculation)
        session.flush()
        for role, field_id in result.field_links:
            session.add(
                CalculationInput(
                    calculation_id=calculation.id,
                    field_id=uuid.UUID(field_id),
                    role=role[:120],
                )
            )
    run = CalculationRun(
        deal_id=job.deal_id,
        job_id=job.id,
        engine_version=ENGINE_VERSION,
        schema_version=schema_version,
        input_fingerprint=digest,
        result_count=len(results),
        created_at=now,
    )
    session.add(run)
    session.flush()
    record_audit(
        session,
        action="calculation.completed",
        entity_type="calculation_run",
        entity_id=run.id,
        deal_id=job.deal_id,
        actor_type="system",
        after={
            "engine_version": ENGINE_VERSION,
            "schema_version": schema_version,
            "input_fingerprint": digest,
            "result_count": len(results),
            "blocked_count": blocked,
        },
        request_id=job.request_id,
        occurred_at=now,
    )
    job.payload = {
        **(job.payload or {}),
        "schema_version": schema_version,
        "result_count": len(results),
        "blocked_count": blocked,
    }
    session.flush()


def fingerprint(fields: list[ExtractedField]) -> str:
    lines = []
    for field in sorted(fields, key=lambda item: str(item.id)):
        numeric = "" if field.value_numeric is None else format(field.value_numeric, "f")
        lines.append(
            "|".join(
                [
                    str(field.id),
                    field.validation_status,
                    field.field_name,
                    field.period or "",
                    field.entity_label or "",
                    numeric,
                    field.value_text or "",
                ]
            )
        )
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def resolve_facts(fields: list[ExtractedField], documents: dict[uuid.UUID, Document]) -> dict[str, Fact]:
    grouped: dict[str, list[ExtractedField]] = {}
    for field in fields:
        grouped.setdefault(fact_key(field.field_name, field.period, field.entity_label), []).append(field)
    facts: dict[str, Fact] = {}
    for key, group in grouped.items():
        spec = SPECS_BY_NAME.get(group[0].field_name)
        valid = [row for row in group if row.validation_status == "valid"]
        conflict = [row for row in group if row.validation_status == "conflict"]
        unverified = [row for row in group if row.validation_status == "unverified"]
        if conflict or (len(valid) >= 2 and not _agrees(spec.kind if spec else "text", valid)):
            chosen = conflict or valid
            facts[key] = Fact(
                status="conflict",
                numeric=chosen[0].value_numeric,
                text=chosen[0].value_text,
                field_ids=tuple(str(row.id) for row in chosen),
            )
            continue
        if valid:
            best = min(valid, key=lambda row: _rank(documents, row.document_id))
            ordered = [best, *[row for row in valid if row.id != best.id]]
            facts[key] = Fact(
                status="usable",
                numeric=best.value_numeric,
                text=best.value_text,
                field_ids=tuple(str(row.id) for row in ordered),
            )
            continue
        if unverified:
            facts[key] = Fact(
                status="unverified",
                numeric=unverified[0].value_numeric,
                text=unverified[0].value_text,
                field_ids=tuple(str(row.id) for row in unverified),
            )
    return facts


def _rank(documents: dict[uuid.UUID, Document], document_id: uuid.UUID) -> int:
    document = documents.get(document_id)
    if document is None:
        return 10_000
    return document.source_rank


def _agrees(kind: str, rows: list[ExtractedField]) -> bool:
    if kind in NUMERIC_KINDS:
        numbers = [row.value_numeric for row in rows]
        if any(number is None for number in numbers):
            return False
        first = numbers[0]
        assert first is not None
        return all(number is not None and values_agree(kind, first, number) for number in numbers)
    texts = [row.value_text or "" for row in rows]
    return all(texts_agree(texts[0], other) for other in texts)
