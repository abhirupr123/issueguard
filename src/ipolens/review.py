"""Reviewer corrections, conflict resolution, comments, and approval.

A correction inserts a new field row. The extracted value on the old row is
not updated. Resolving a conflict records the reviewer's choice and the
rationale. It does not apply the source hierarchy by itself. The same
transaction queues calculation. That job queues policy after the new
calculation rows exist. Queuing policy here as well would share the
correction's timestamp, and the claim breaks that tie on a random job id.
"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ipolens.audit import record_audit
from ipolens.config import Settings
from ipolens.domain import DEAL_INPUT_NAMES, MONEY_INPUT_NAMES, PRICE_INPUT_NAMES
from ipolens.errors import BadRequest, Conflict, Forbidden, NotFound
from ipolens.field_schema import SCHEMA_VERSION
from ipolens.jobs import enqueue_followup
from ipolens.models import (
    Approval,
    Deal,
    DealInput,
    Document,
    ExceptionComment,
    ExceptionReport,
    ExtractedField,
    PolicyCheck,
    User,
)
from ipolens.money import SCALE_TO_INR, parse_number, quantize, to_inr
from ipolens.outbox import emit_outbox
from ipolens.policy_job import enqueue_policy_evaluation

APPROVAL_STATUSES = ("draft", "in_review", "approved", "rejected")
FINAL_DECISIONS = frozenset({"approved", "rejected"})


def canonical_amount(name: str, raw: str, scale: str) -> tuple[Decimal, str, str]:
    if name not in DEAL_INPUT_NAMES:
        raise BadRequest(f"unknown deal input: {name}")
    try:
        amount = parse_number(raw)
    except Exception as exc:
        raise BadRequest("value is not a number") from exc
    if name in MONEY_INPUT_NAMES:
        if scale not in SCALE_TO_INR:
            raise BadRequest("money inputs use crore, lakh, thousand, or unit")
        return to_inr(amount, scale), "INR", f"{raw} {scale}"
    if name in PRICE_INPUT_NAMES:
        if scale not in {"unit", "INR"}:
            raise BadRequest("a price is in rupees per share")
        return quantize(amount), "INR", raw
    raise BadRequest(f"unknown deal input: {name}")


def set_deal_input(
    session: Session,
    *,
    deal: Deal,
    user: User,
    name: str,
    raw: str,
    scale: str,
    reason: str | None,
    settings: Settings,
    now: datetime,
    request_id: str | None,
) -> DealInput:
    numeric, unit, printed = canonical_amount(name, raw, scale)
    previous = session.scalar(
        select(DealInput).where(
            DealInput.deal_id == deal.id,
            DealInput.name == name,
            DealInput.is_current.is_(True),
        )
    )
    before = None
    if previous is not None:
        before = {"value_numeric": _fmt(previous.value_numeric), "is_current": True}
        previous.is_current = False
    row = DealInput(
        deal_id=deal.id,
        name=name,
        value_numeric=numeric,
        value_text=printed,
        unit=unit,
        is_current=True,
        supersedes_id=None if previous is None else previous.id,
        correction_reason=reason,
        created_by=user.id,
        created_at=now,
    )
    session.add(row)
    session.flush()
    record_audit(
        session,
        action="deal_input.recorded",
        entity_type="deal_input",
        entity_id=row.id,
        deal_id=deal.id,
        actor_type="user",
        actor_id=user.id,
        actor_role=user.role,
        before=before,
        after={
            "name": name,
            "value_numeric": _fmt(numeric),
            "value_text": printed,
            "unit": unit,
            "version": 1 if previous is None else 2,
        },
        reason=reason,
        request_id=request_id,
        occurred_at=now,
    )
    enqueue_policy_evaluation(
        session,
        deal_id=deal.id,
        settings=settings,
        request_id=request_id,
        now=now,
    )
    return row


def comment_on_exception(
    session: Session,
    *,
    deal_id: uuid.UUID,
    exception_id: uuid.UUID,
    user: User,
    body: str,
    now: datetime,
    request_id: str | None,
) -> ExceptionComment:
    text = body.strip()
    if not text:
        raise BadRequest("a comment needs text")
    exception = _exception(session, deal_id, exception_id)
    comment = ExceptionComment(
        exception_id=exception.id,
        deal_id=deal_id,
        body=text,
        author_id=user.id,
        created_at=now,
    )
    session.add(comment)
    session.flush()
    record_audit(
        session,
        action="exception.commented",
        entity_type="exception_comment",
        entity_id=comment.id,
        deal_id=deal_id,
        actor_type="user",
        actor_id=user.id,
        actor_role=user.role,
        after={"exception_id": str(exception.id), "body": text},
        reason=text,
        request_id=request_id,
        occurred_at=now,
    )
    return comment


def resolve_exception(
    session: Session,
    *,
    deal_id: uuid.UUID,
    exception_id: uuid.UUID,
    user: User,
    rationale: str,
    field_id: uuid.UUID | None,
    settings: Settings,
    now: datetime,
    request_id: str | None,
) -> ExceptionReport:
    text = rationale.strip()
    if not text:
        raise BadRequest("a resolution needs a rationale")
    exception = _exception(session, deal_id, exception_id)
    if exception.status != "open":
        raise Conflict("exception is already closed")
    chosen: ExtractedField | None = None
    if exception.kind == "conflict":
        if field_id is None:
            raise BadRequest("resolving a conflict means picking one cited value")
        candidate_ids = {str(item) for item in exception.details.get("candidate_ids", [])}
        if str(field_id) not in candidate_ids:
            raise BadRequest("the chosen value is not one of the conflicting citations")
        chosen = session.get(ExtractedField, field_id)
        if chosen is None or chosen.deal_id != deal_id:
            raise NotFound("field not found")
        _supersede_fact(session, chosen, now)
        successor = _copy_value(
            chosen,
            user=user,
            reason=text,
            now=now,
            value_numeric=chosen.value_numeric,
            value_text=chosen.value_text,
        )
        session.add(successor)
        session.flush()
        _audit_field_version(
            session,
            old=chosen,
            new=successor,
            user=user,
            reason=text,
            now=now,
            request_id=request_id,
            action="field.resolved",
        )
        exception.resolution_value = successor.value_text or _fmt(successor.value_numeric)
        exception.related_field_id = successor.id
    elif field_id is not None:
        raise BadRequest("only a conflict is resolved by picking a value")
    before = {"status": "open"}
    exception.status = "resolved"
    exception.resolution_rationale = text
    exception.resolved_by = user.id
    exception.resolved_at = now
    record_audit(
        session,
        action="exception.resolved",
        entity_type="exception",
        entity_id=exception.id,
        deal_id=deal_id,
        actor_type="user",
        actor_id=user.id,
        actor_role=user.role,
        before=before,
        after={
            "status": "resolved",
            "resolution_value": exception.resolution_value,
            "chosen_field_id": None if chosen is None else str(chosen.id),
        },
        reason=text,
        request_id=request_id,
        occurred_at=now,
    )
    if exception.kind == "conflict":
        _enqueue_downstream(session, deal_id, settings, request_id, now)
    return exception


def correct_field(
    session: Session,
    *,
    deal_id: uuid.UUID,
    field_id: uuid.UUID,
    user: User,
    reason: str,
    value_numeric: Decimal | None,
    value_text: str | None,
    settings: Settings,
    now: datetime,
    request_id: str | None,
) -> ExtractedField:
    text = reason.strip()
    if not text:
        raise BadRequest("a correction needs a reason")
    if value_numeric is None and (value_text is None or not value_text.strip()):
        raise BadRequest("a correction needs a value")
    field = session.get(ExtractedField, field_id)
    if field is None or field.deal_id != deal_id:
        raise NotFound("field not found")
    _supersede_fact(session, field, now)
    successor = _copy_value(
        field,
        user=user,
        reason=text,
        now=now,
        value_numeric=value_numeric if value_numeric is not None else field.value_numeric,
        value_text=value_text.strip() if value_text else _fmt(value_numeric),
    )
    if value_numeric is not None:
        successor.value_numeric = value_numeric
    session.add(successor)
    session.flush()
    _audit_field_version(
        session,
        old=field,
        new=successor,
        user=user,
        reason=text,
        now=now,
        request_id=request_id,
        action="field.corrected",
    )
    emit_outbox(
        session,
        aggregate_type="extracted_field",
        aggregate_id=successor.id,
        event_type="reviewer.correction",
        payload={
            "deal_id": str(deal_id),
            "field_id": str(successor.id),
            "supersedes_field_id": str(field.id),
            "field_name": successor.field_name,
            "reason": text,
        },
        idempotency_key=f"reviewer.correction:{successor.id}",
        occurred_at=now,
    )
    _enqueue_downstream(session, deal_id, settings, request_id, now)
    return successor


def note_policy_check(
    session: Session,
    *,
    deal_id: uuid.UUID,
    check_id: uuid.UUID,
    user: User,
    note: str,
    now: datetime,
    request_id: str | None,
) -> PolicyCheck:
    text = note.strip()
    if not text:
        raise BadRequest("a reviewer note needs text")
    check = session.get(PolicyCheck, check_id)
    if check is None or check.deal_id != deal_id:
        raise NotFound("policy check not found")
    before = {"reviewer_note": check.reviewer_note}
    check.reviewer_note = text
    check.reviewer_id = user.id
    record_audit(
        session,
        action="policy_check.noted",
        entity_type="policy_check",
        entity_id=check.id,
        deal_id=deal_id,
        actor_type="user",
        actor_id=user.id,
        actor_role=user.role,
        before=before,
        after={"reviewer_note": text, "rule_code": check.rule_code},
        reason=text,
        request_id=request_id,
        occurred_at=now,
    )
    return check


def record_approval(
    session: Session,
    *,
    deal: Deal,
    user: User,
    decision: str,
    comment: str | None,
    now: datetime,
    request_id: str | None,
    settings: object | None = None,
) -> Approval:
    if decision not in APPROVAL_STATUSES:
        raise BadRequest("approval status must be draft, in_review, approved, or rejected")
    text = None if comment is None else comment.strip()
    approver_id = None
    decided_at = None
    if decision in FINAL_DECISIONS:
        if user.role not in {"approver", "admin"}:
            raise Forbidden("only an approver can approve or reject")
        if decision == "rejected" and not text:
            raise BadRequest("a rejection needs a comment")
        if decision == "approved" and open_critical_count(session, deal.id) > 0:
            raise Conflict("critical exceptions are still open")
        approver_id = user.id
        decided_at = now
    previous = session.scalars(
        select(Approval).where(Approval.deal_id == deal.id, Approval.is_current.is_(True))
    ).all()
    for row in previous:
        row.is_current = False
    approval = Approval(
        deal_id=deal.id,
        decision=decision,
        is_current=True,
        approver_id=approver_id,
        decided_at=decided_at,
        comment=text,
        created_at=now,
    )
    session.add(approval)
    session.flush()
    record_audit(
        session,
        action="approval.recorded",
        entity_type="approval",
        entity_id=approval.id,
        deal_id=deal.id,
        actor_type="user",
        actor_id=user.id,
        actor_role=user.role,
        before={"decision": previous[-1].decision} if previous else None,
        after={"decision": decision, "approver_id": None if approver_id is None else str(approver_id)},
        reason=text,
        request_id=request_id,
        occurred_at=now,
    )
    if decision in FINAL_DECISIONS:
        event_type = "deal.approved" if decision == "approved" else "deal.rejected"
        emit_outbox(
            session,
            aggregate_type="deal",
            aggregate_id=deal.id,
            event_type=event_type,
            payload={
                "deal_id": str(deal.id),
                "approval_id": str(approval.id),
                "decision": decision,
            },
            idempotency_key=f"{event_type}:{approval.id}",
            occurred_at=now,
        )
    if settings is not None:
        from ipolens.render_job import enqueue_render

        enqueue_render(
            session,
            deal_id=deal.id,
            settings=settings,  # type: ignore[arg-type]
            now=now,
            request_id=request_id,
        )
    return approval


def open_critical_count(session: Session, deal_id: uuid.UUID) -> int:
    count = session.scalar(
        select(func.count())
        .select_from(ExceptionReport)
        .where(
            ExceptionReport.deal_id == deal_id,
            ExceptionReport.status == "open",
            ExceptionReport.severity == "critical",
        )
    )
    return int(count or 0)


def _enqueue_downstream(
    session: Session,
    deal_id: uuid.UUID,
    settings: Settings,
    request_id: str | None,
    now: datetime,
) -> None:
    # Policy is queued by the calculation job once the new rows are stored.
    # A policy job created here would share `now` with the calculation, and
    # claim order would follow a random job id.
    enqueue_followup(
        session,
        deal_id=deal_id,
        document_id=None,
        kind="calculate",
        payload={"schema_version": SCHEMA_VERSION, "engine_version": "1"},
        settings=settings,
        now=now,
        request_id=request_id,
    )


def _exception(session: Session, deal_id: uuid.UUID, exception_id: uuid.UUID) -> ExceptionReport:
    exception = session.get(ExceptionReport, exception_id)
    if exception is None or exception.deal_id != deal_id:
        raise NotFound("exception not found")
    return exception


def _supersede_fact(session: Session, field: ExtractedField, now: datetime) -> None:
    del now
    rows = session.scalars(
        select(ExtractedField).where(
            ExtractedField.deal_id == field.deal_id,
            ExtractedField.field_name == field.field_name,
            ExtractedField.period == field.period,
            ExtractedField.entity_label == field.entity_label,
            ExtractedField.is_current.is_(True),
        )
    ).all()
    for row in rows:
        row.is_current = False
    field.is_current = False


def _copy_value(
    old: ExtractedField,
    *,
    user: User,
    reason: str,
    now: datetime,
    value_numeric: Decimal | None,
    value_text: str | None,
) -> ExtractedField:
    return ExtractedField(
        deal_id=old.deal_id,
        document_id=old.document_id,
        page_id=old.page_id,
        field_name=old.field_name,
        value_text=value_text,
        value_numeric=value_numeric,
        unit=old.unit,
        period=old.period,
        confidence=Decimal("1.0000"),
        validation_status="valid",
        citation_page_number=old.citation_page_number,
        citation_section=old.citation_section,
        citation_bbox=old.citation_bbox,
        span_start=old.span_start,
        span_end=old.span_end,
        citation_excerpt=old.citation_excerpt,
        extractor="human",
        llm_provider=None,
        is_current=True,
        supersedes_field_id=old.id,
        correction_reason=reason,
        created_by=user.id,
        schema_version=old.schema_version,
        stated_scale=old.stated_scale,
        canonical_unit=old.canonical_unit,
        extraction_method=old.extraction_method,
        entity_label=old.entity_label,
        created_at=now,
    )


def _audit_field_version(
    session: Session,
    *,
    old: ExtractedField,
    new: ExtractedField,
    user: User,
    reason: str,
    now: datetime,
    request_id: str | None,
    action: str,
) -> None:
    document = session.get(Document, old.document_id)
    version = _field_version(session, new)
    record_audit(
        session,
        action=action,
        entity_type="extracted_field",
        entity_id=new.id,
        deal_id=new.deal_id,
        actor_type="user",
        actor_id=user.id,
        actor_role=user.role,
        before={
            "field_id": str(old.id),
            "value_numeric": _fmt(old.value_numeric),
            "value_text": old.value_text,
            "is_current": False,
        },
        after={
            "field_id": str(new.id),
            "field_name": new.field_name,
            "original_value": old.value_text or _fmt(old.value_numeric),
            "revised_value": new.value_text or _fmt(new.value_numeric),
            "supersedes_field_id": str(old.id),
            "version": version,
            "filename": None if document is None else document.filename,
            "page": new.citation_page_number,
            "section": new.citation_section,
            "validation_status": "valid",
        },
        reason=reason,
        request_id=request_id,
        occurred_at=now,
    )


def _field_version(session: Session, field: ExtractedField) -> int:
    version = 1
    current = field
    seen: set[uuid.UUID] = set()
    while current.supersedes_field_id and current.supersedes_field_id not in seen:
        seen.add(current.id)
        parent = session.get(ExtractedField, current.supersedes_field_id)
        if parent is None:
            break
        version += 1
        current = parent
    return version


def _fmt(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")
