"""Evaluate a policy pack for one deal and store the compliance records.

The job is idempotent on (deal, policy code, policy version, input snapshot).
The snapshot covers current fields, current calculations, deal inputs, the
age of market snapshots, and the pack document. A second run with the same
snapshot audits a replay and does not insert another conclusion.

Uncertain inputs become manual_review. An unknown or unconfirmed pack version
blocks the overall conclusion and does not mark a rule pass.
"""

import hashlib
import json
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ipolens.audit import record_audit
from ipolens.config import Settings
from ipolens.domain import TIMESTAMP_REQUIRED_TYPES
from ipolens.exceptions_flow import POLICY_EXCEPTION_KINDS, supersede_policy_exceptions
from ipolens.field_schema import NUMERIC_KINDS, SPECS_BY_NAME, fact_key
from ipolens.models import (
    Calculation,
    CalculationInput,
    DealInput,
    Document,
    ExceptionReport,
    ExtractedField,
    Job,
    PolicyCheck,
    PolicyPack,
    PolicyRun,
    utcnow,
)
from ipolens.outbox import emit_outbox
from ipolens.policies import PolicyPackDef, PolicyRuleDef, load_sample_policy, pack_from_document
from ipolens.policy_engine import (
    MANDATORY_RULES,
    PolicyInput,
    evaluate,
)

CRITICAL_FORMULAS = frozenset({"post_issue_mcap_lower", "post_issue_mcap_upper", "post_issue_free_float_pct"})


def handle_evaluate_policy(session: Session, job: Job, settings: Settings, store: object) -> None:
    del store
    code = str((job.payload or {}).get("policy_code") or "sample_institutional")
    version = str((job.payload or {}).get("policy_version") or "1")
    pack, pack_row, known, confirmed = resolve_pack(session, code, version)
    fields = list(
        session.scalars(
            select(ExtractedField).where(
                ExtractedField.deal_id == job.deal_id,
                ExtractedField.is_current.is_(True),
            )
        ).all()
    )
    calculations = list(
        session.scalars(
            select(Calculation).where(
                Calculation.deal_id == job.deal_id,
                Calculation.is_current.is_(True),
            )
        ).all()
    )
    deal_inputs = list(
        session.scalars(
            select(DealInput).where(DealInput.deal_id == job.deal_id, DealInput.is_current.is_(True))
        ).all()
    )
    documents = list(session.scalars(select(Document).where(Document.deal_id == job.deal_id)).all())
    links = _links_for(session, [row.id for row in calculations])
    digest = snapshot_hash(fields, calculations, deal_inputs, documents, pack)
    existing = session.scalar(
        select(PolicyRun).where(
            PolicyRun.deal_id == job.deal_id,
            PolicyRun.policy_code == pack.code,
            PolicyRun.policy_version == pack.version,
            PolicyRun.input_fingerprint == digest,
        )
    )
    if existing is not None:
        record_audit(
            session,
            action="policy.idempotent_replay",
            entity_type="policy_run",
            entity_id=existing.id,
            deal_id=job.deal_id,
            actor_type="system",
            after={
                "policy_code": pack.code,
                "policy_version": pack.version,
                "input_fingerprint": digest,
                "overall_status": existing.overall_status,
            },
            request_id=job.request_id,
        )
        job.payload = {
            **(job.payload or {}),
            "idempotent_replay": True,
            "input_fingerprint": digest,
            "policy_run_id": str(existing.id),
        }
        session.flush()
        _queue_render(session, job, settings)
        return

    threshold = Decimal(settings.low_confidence_below)
    documents_by_id = {document.id: document for document in documents}
    inputs = build_inputs(
        fields,
        calculations,
        deal_inputs,
        documents_by_id,
        links,
        low_confidence_below=threshold,
    )
    evaluation = evaluate(pack, inputs, known=known, confirmed=confirmed)
    now = utcnow()
    previous = session.scalars(
        select(PolicyCheck).where(PolicyCheck.deal_id == job.deal_id, PolicyCheck.is_current.is_(True))
    ).all()
    for row in previous:
        row.is_current = False
    session.flush()
    run = PolicyRun(
        deal_id=job.deal_id,
        policy_pack_id=None if pack_row is None else pack_row.id,
        job_id=job.id,
        policy_code=pack.code,
        policy_version=pack.version,
        input_fingerprint=digest,
        overall_status=evaluation.overall_status,
        overall_reason=evaluation.overall_reason,
        check_count=len(evaluation.checks),
        created_at=now,
    )
    session.add(run)
    session.flush()
    stored: list[PolicyCheck] = []
    for check in evaluation.checks:
        row = PolicyCheck(
            deal_id=job.deal_id,
            rule_code=check.rule_id,
            policy_clause=check.policy_clause,
            policy_version=pack.version,
            threshold_text=check.threshold_text,
            actual_value_text=check.actual_text,
            actual_value_numeric=check.actual_numeric,
            status=check.status,
            policy_pack_id=None if pack_row is None else pack_row.id,
            policy_run_id=run.id,
            comparator=check.operator,
            unit=check.unit,
            applicability=check.applicability,
            input_lineage={
                "inputs": [dict(item) for item in check.lineage],
                "input_ids": list(check.input_ids),
            },
            reason=check.reason,
            details={"clause": check.clause, **check.details},
            is_current=True,
            created_at=now,
        )
        session.add(row)
        stored.append(row)
    session.flush()
    opened = open_policy_exceptions(
        session,
        deal_id=job.deal_id,
        checks=stored,
        fields=fields,
        calculations=calculations,
        documents=documents,
        now=now,
        low_confidence_below=threshold,
        max_age=timedelta(hours=settings.market_data_max_age_hours),
        request_id=job.request_id,
    )
    for item in opened:
        record_audit(
            session,
            action="exception.opened",
            entity_type="exception",
            entity_id=item.id,
            deal_id=job.deal_id,
            actor_type="system",
            after={"kind": item.kind, "severity": item.severity, "summary": item.summary},
            request_id=job.request_id,
            occurred_at=now,
        )
    record_audit(
        session,
        action="policy.completed",
        entity_type="policy_run",
        entity_id=run.id,
        deal_id=job.deal_id,
        actor_type="system",
        after={
            "policy_code": pack.code,
            "policy_version": pack.version,
            "input_fingerprint": digest,
            "overall_status": evaluation.overall_status,
            "check_count": len(stored),
            "known": known,
            "confirmed": confirmed,
        },
        request_id=job.request_id,
        occurred_at=now,
    )
    emit_outbox(
        session,
        aggregate_type="policy_run",
        aggregate_id=run.id,
        event_type="policy.evaluated",
        payload={
            "deal_id": str(job.deal_id),
            "policy_run_id": str(run.id),
            "policy_code": pack.code,
            "policy_version": pack.version,
            "overall_status": evaluation.overall_status,
            "check_count": len(stored),
        },
        idempotency_key=f"policy.evaluated:{run.id}",
        occurred_at=now,
    )
    job.payload = {
        **(job.payload or {}),
        "policy_code": pack.code,
        "policy_version": pack.version,
        "input_fingerprint": digest,
        "overall_status": evaluation.overall_status,
        "check_count": len(stored),
        "policy_run_id": str(run.id),
    }
    session.flush()
    _queue_render(session, job, settings)


def _queue_render(session: Session, job: Job, settings: Settings) -> None:
    from ipolens.render_job import enqueue_render

    enqueue_render(
        session,
        deal_id=job.deal_id,
        settings=settings,
        now=utcnow(),
        request_id=job.request_id,
    )


def resolve_pack(
    session: Session, code: str, version: str
) -> tuple[PolicyPackDef, PolicyPack | None, bool, bool]:
    sample = load_sample_policy()
    row = session.scalar(select(PolicyPack).where(PolicyPack.code == code, PolicyPack.version == version))
    if code == sample.code and version == sample.version:
        if row is None:
            # Two deals can evaluate the bundled pack at the same time. The
            # loser of the insert waits on the unique key, then reads the row
            # the winner committed. A savepoint keeps that from aborting the job.
            try:
                with session.begin_nested():
                    row = PolicyPack(
                        code=sample.code,
                        name=sample.name,
                        version=sample.version,
                        description=sample.description,
                        document=sample.as_document(),
                    )
                    session.add(row)
                    session.flush()
            except IntegrityError as exc:
                if getattr(exc.orig, "sqlstate", None) != "23505":
                    raise
                row = session.scalar(
                    select(PolicyPack).where(PolicyPack.code == code, PolicyPack.version == version)
                )
                if row is None:
                    raise
        return sample, row, True, sample.confirmed
    if row is not None:
        loaded = pack_from_document(row.document)
        return loaded, row, True, loaded.confirmed and loaded.version == version
    unknown = PolicyPackDef(
        code=code or "unknown",
        name="Unknown policy pack",
        version=version or "unknown",
        description="This version is not a confirmed pack.",
        rules=(
            PolicyRuleDef(
                id="POLICY_VERSION",
                title="Policy pack version",
                description="A conclusion requires a known, confirmed pack version.",
                metric="policy_version",
                comparator="eq",
                threshold=version or "unknown",
                unit="version",
                clause="0",
                clause_text="A policy conclusion requires a known, confirmed pack version.",
                applicability="Applies until a confirmed pack version is selected.",
            ),
        ),
        confirmed=False,
    )
    return unknown, None, False, False


def snapshot_hash(
    fields: list[ExtractedField],
    calculations: list[Calculation],
    deal_inputs: list[DealInput],
    documents: list[Document],
    pack: PolicyPackDef,
) -> str:
    lines: list[str] = []
    for field in sorted(fields, key=lambda item: str(item.id)):
        numeric = "" if field.value_numeric is None else format(field.value_numeric, "f")
        confidence = "" if field.confidence is None else format(field.confidence, "f")
        lines.append(
            "field|"
            + "|".join(
                [
                    str(field.id),
                    field.validation_status,
                    field.field_name,
                    field.period or "",
                    field.entity_label or "",
                    numeric,
                    field.value_text or "",
                    confidence,
                ]
            )
        )
    ordered = sorted(calculations, key=lambda item: (item.formula_id, item.period or "", str(item.id)))
    for calculation in ordered:
        numeric = "" if calculation.result_numeric is None else format(calculation.result_numeric, "f")
        lines.append(
            "calc|"
            + "|".join(
                [
                    str(calculation.id),
                    calculation.formula_id,
                    calculation.period or "",
                    calculation.exception_status,
                    numeric,
                ]
            )
        )
    for item in sorted(deal_inputs, key=lambda row: row.name):
        numeric = "" if item.value_numeric is None else format(item.value_numeric, "f")
        lines.append(f"input|{item.id}|{item.name}|{numeric}|{item.value_text or ''}")
    for document in sorted(documents, key=lambda row: str(row.id)):
        if not document.is_current:
            continue
        retrieved = "" if document.source_retrieved_at is None else document.source_retrieved_at.isoformat()
        lines.append(f"document|{document.id}|{document.document_type}|{retrieved}")
    lines.append("pack|" + json.dumps(pack.as_document(), sort_keys=True, separators=(",", ":")))
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def build_inputs(
    fields: list[ExtractedField],
    calculations: list[Calculation],
    deal_inputs: list[DealInput],
    documents: dict[uuid.UUID, Document],
    links: dict[uuid.UUID, list[CalculationInput]],
    *,
    low_confidence_below: Decimal,
) -> dict[str, PolicyInput]:
    inputs: dict[str, PolicyInput] = {}
    grouped: dict[str, list[ExtractedField]] = {}
    for field in fields:
        grouped.setdefault(fact_key(field.field_name, field.period, field.entity_label), []).append(field)
    for key, group in grouped.items():
        name, period, _entity = key.split("|", 2)
        label = f"{name}:{period}" if period else name
        inputs[label] = _field_input(label, group, documents, low_confidence_below)
    for calculation in calculations:
        field_ids = tuple(str(link.field_id) for link in links.get(calculation.id, []))
        status = "usable"
        if calculation.exception_status != "none":
            status = "blocked"
        elif _linked_low(fields, field_ids, low_confidence_below):
            status = "low_confidence"
        inputs[calculation.formula_id] = PolicyInput(
            name=calculation.formula_id,
            status=status,
            numeric=calculation.result_numeric,
            text=calculation.result_text,
            input_id=str(calculation.id),
            input_ids=(str(calculation.id), *field_ids),
            reason=calculation.blocked_reason,
        )
    for item in deal_inputs:
        inputs[item.name] = PolicyInput(
            name=item.name,
            status="usable" if item.value_numeric is not None else "missing",
            numeric=item.value_numeric,
            text=item.value_text,
            input_id=str(item.id),
        )
    return inputs


def open_policy_exceptions(
    session: Session,
    *,
    deal_id: uuid.UUID,
    checks: list[PolicyCheck],
    fields: list[ExtractedField],
    calculations: list[Calculation],
    documents: list[Document],
    now: object,
    low_confidence_below: Decimal,
    max_age: timedelta,
    request_id: str | None = None,
) -> list[ExceptionReport]:
    opened: list[ExceptionReport] = []
    live: dict[str, set[str]] = {kind: set() for kind in POLICY_EXCEPTION_KINDS}
    for check in checks:
        if check.status in {"pass", "blocked"}:
            continue
        if check.status == "fail" or (check.status == "manual_review" and check.rule_code in MANDATORY_RULES):
            severity = "critical"
        else:
            severity = "non_critical"
        policy_details = {"dedup_key": f"policy:{check.rule_code}:{check.status}"}
        live["policy_breach"].add(str(policy_details["dedup_key"]))
        opened.extend(
            _open_once(
                session,
                deal_id=deal_id,
                kind="policy_breach",
                severity=severity,
                summary=f"{check.rule_code} is {check.status}",
                details={
                    **policy_details,
                    "rule_code": check.rule_code,
                    "status": check.status,
                    "reason": check.reason,
                    "policy_clause": check.policy_clause,
                    "input_ids": (check.input_lineage or {}).get("input_ids", []),
                },
                related_policy_check_id=check.id,
                now=now,
            )
        )
    for calculation in calculations:
        if calculation.exception_status == "none":
            continue
        severity = "critical" if calculation.formula_id in CRITICAL_FORMULAS else "non_critical"
        calc_key = f"calculation:{calculation.id}:{calculation.exception_status}"
        live["unsupported_calculation"].add(calc_key)
        opened.extend(
            _open_once(
                session,
                deal_id=deal_id,
                kind="unsupported_calculation",
                severity=severity,
                summary=f"{calculation.formula_id} is {calculation.exception_status}",
                details={
                    "dedup_key": calc_key,
                    "formula_id": calculation.formula_id,
                    "exception_status": calculation.exception_status,
                    "reason": calculation.blocked_reason,
                },
                related_calculation_id=calculation.id,
                now=now,
            )
        )
    for field in fields:
        if field.validation_status != "valid":
            continue
        if field.confidence is None or field.confidence >= low_confidence_below:
            continue
        spec = SPECS_BY_NAME.get(field.field_name)
        numeric_or_rating = spec is not None and spec.kind in NUMERIC_KINDS | {"rating"}
        severity = "critical" if numeric_or_rating else "non_critical"
        low_key = f"low_confidence:{field.id}"
        live["low_confidence"].add(low_key)
        opened.extend(
            _open_once(
                session,
                deal_id=deal_id,
                kind="low_confidence",
                severity=severity,
                summary=f"{field.field_name} is below the confidence floor",
                details={
                    "dedup_key": low_key,
                    "field_id": str(field.id),
                    "field_name": field.field_name,
                    "confidence": format(field.confidence, "f"),
                },
                related_field_id=field.id,
                now=now,
            )
        )
    if isinstance(now, datetime):
        moment = now
    else:
        moment = utcnow()
    for document in documents:
        if not document.is_current or document.document_type not in TIMESTAMP_REQUIRED_TYPES:
            continue
        if document.source_retrieved_at is None:
            continue
        age = moment - document.source_retrieved_at  # type: ignore[operator]
        if age <= max_age:
            continue
        stale_key = f"stale:{document.id}"
        live["stale_market"].add(stale_key)
        opened.extend(
            _open_once(
                session,
                deal_id=deal_id,
                kind="stale_market",
                severity="critical",
                summary=f"{document.document_type} snapshot is older than the configured age",
                details={
                    "dedup_key": stale_key,
                    "document_id": str(document.id),
                    "document_type": document.document_type,
                    "source_retrieved_at": document.source_retrieved_at.isoformat(),
                    "filename": document.filename,
                },
                related_document_id=document.id,
                now=now,
            )
        )
    supersede_policy_exceptions(
        session,
        deal_id=deal_id,
        live_keys=live,
        now=moment,
        request_id=request_id,
    )
    return opened


def _open_once(
    session: Session,
    *,
    deal_id: uuid.UUID,
    kind: str,
    severity: str,
    summary: str,
    details: dict,
    now: object,
    related_policy_check_id: uuid.UUID | None = None,
    related_calculation_id: uuid.UUID | None = None,
    related_field_id: uuid.UUID | None = None,
    related_document_id: uuid.UUID | None = None,
) -> list[ExceptionReport]:
    existing = session.scalars(
        select(ExceptionReport).where(
            ExceptionReport.deal_id == deal_id,
            ExceptionReport.kind == kind,
            ExceptionReport.status == "open",
        )
    ).all()
    dedup = details.get("dedup_key")
    for item in existing:
        if item.details.get("dedup_key") == dedup:
            return []
    row = ExceptionReport(
        deal_id=deal_id,
        kind=kind,
        severity=severity,
        status="open",
        summary=summary,
        details=details,
        related_policy_check_id=related_policy_check_id,
        related_calculation_id=related_calculation_id,
        related_field_id=related_field_id,
        related_document_id=related_document_id,
        created_at=now,  # type: ignore[arg-type]
    )
    session.add(row)
    session.flush()
    return [row]


def _field_input(
    label: str,
    group: list[ExtractedField],
    documents: dict[uuid.UUID, Document],
    low_confidence_below: Decimal,
) -> PolicyInput:
    conflict = [row for row in group if row.validation_status == "conflict"]
    unverified = [row for row in group if row.validation_status == "unverified"]
    valid = [row for row in group if row.validation_status == "valid"]
    if conflict:
        return _from_rows(label, "conflict", conflict, "sources disagree")
    if unverified and not valid:
        return _from_rows(label, "unverified", unverified, "citation did not match the stored page")
    if not valid:
        return PolicyInput(name=label, status="missing", reason="missing")
    best = min(valid, key=lambda row: _rank(documents, row.document_id))
    status = "usable"
    reason = None
    if best.confidence is None or best.confidence < low_confidence_below:
        status = "low_confidence"
        reason = "confidence is below the floor"
    return PolicyInput(
        name=label,
        status=status,
        numeric=best.value_numeric,
        text=best.value_text,
        input_id=str(best.id),
        input_ids=tuple(str(row.id) for row in valid),
        reason=reason,
    )


def _from_rows(label: str, status: str, rows: list[ExtractedField], reason: str) -> PolicyInput:
    first = rows[0]
    return PolicyInput(
        name=label,
        status=status,
        numeric=first.value_numeric,
        text=first.value_text,
        input_id=str(first.id),
        input_ids=tuple(str(row.id) for row in rows),
        reason=reason,
    )


def _rank(documents: dict[uuid.UUID, Document], document_id: uuid.UUID) -> int:
    document = documents.get(document_id)
    if document is None:
        return 10_000
    return document.source_rank


def _linked_low(fields: list[ExtractedField], field_ids: tuple[str, ...], floor: Decimal) -> bool:
    by_id = {str(field.id): field for field in fields}
    for field_id in field_ids:
        field = by_id.get(field_id)
        if field is None:
            continue
        if field.confidence is None or field.confidence < floor:
            return True
    return False


def enqueue_policy_evaluation(
    session: Session,
    *,
    deal_id: uuid.UUID,
    settings: Settings,
    request_id: str | None,
    code: str | None = None,
    version: str | None = None,
    now: object | None = None,
):
    """Queue evaluate_policy. A queued job for the same pack version is left in place."""
    from ipolens.jobs import enqueue_followup
    from ipolens.models import utcnow as clock

    sample = load_sample_policy()
    moment = now or clock()
    return enqueue_followup(
        session,
        deal_id=deal_id,
        document_id=None,
        kind="evaluate_policy",
        payload={"policy_code": code or sample.code, "policy_version": version or sample.version},
        settings=settings,
        now=moment,  # type: ignore[arg-type]
        request_id=request_id,
    )


def _links_for(session: Session, calculation_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[CalculationInput]]:
    if not calculation_ids:
        return {}
    rows = session.scalars(
        select(CalculationInput).where(CalculationInput.calculation_id.in_(calculation_ids))
    ).all()
    grouped: dict[uuid.UUID, list[CalculationInput]] = {}
    for row in rows:
        grouped.setdefault(row.calculation_id, []).append(row)
    return grouped
