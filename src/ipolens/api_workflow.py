"""Reviewer, approver, and policy routes.

State changes and their audit rows commit together. The source hierarchy is
shown on a conflict and is not applied unless a reviewer picks that value.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select

from ipolens.api import Db, Reader, _deal_or_404
from ipolens.auth import require_roles
from ipolens.errors import BadRequest, Conflict
from ipolens.jobs import admits, enqueue_followup
from ipolens.models import Approval, DealInput, Job, PolicyCheck, PolicyRun, User, utcnow
from ipolens.money import parse_number, quantize
from ipolens.reports import audit_export, audit_export_csv, exception_report, exception_report_csv
from ipolens.review import (
    comment_on_exception,
    correct_field,
    note_policy_check,
    record_approval,
    resolve_exception,
    set_deal_input,
)
from ipolens.schemas import (
    ApprovalCreate,
    ApprovalOut,
    CommentCreate,
    CorrectionCreate,
    DealInputCreate,
    DealInputOut,
    EnqueueOut,
    JobOut,
    NoteCreate,
    PolicyCheckOut,
    PolicyEvaluateCreate,
    ResolveCreate,
)

router = APIRouter()


def _commenter(user: Reader) -> User:
    return require_roles("reviewer", "approver")(user)


def _resolver(user: Reader) -> User:
    return require_roles("reviewer")(user)


Commenter = Annotated[User, Depends(_commenter)]
Resolver = Annotated[User, Depends(_resolver)]


@router.post("/v1/deals/{deal_id}/inputs", response_model=DealInputOut, status_code=201)
@admits
def post_input(
    deal_id: UUID,
    body: DealInputCreate,
    request: Request,
    user: Reader,
    session: Db,
) -> DealInput:
    user = require_roles("analyst", "reviewer")(user)
    deal = _deal_or_404(session, deal_id)
    row = set_deal_input(
        session,
        deal=deal,
        user=user,
        name=body.name,
        raw=body.value,
        scale=body.scale,
        reason=body.reason,
        settings=request.app.state.settings,
        now=utcnow(),
        request_id=request.state.request_id,
    )
    session.commit()
    return row


@router.get("/v1/deals/{deal_id}/inputs", response_model=list[DealInputOut])
def list_inputs(deal_id: UUID, user: Reader, session: Db, current_only: bool = True) -> list[DealInput]:
    del user
    _deal_or_404(session, deal_id)
    query = select(DealInput).where(DealInput.deal_id == deal_id)
    if current_only:
        query = query.where(DealInput.is_current.is_(True))
    return list(session.scalars(query.order_by(DealInput.name, DealInput.created_at)).all())


@router.post("/v1/deals/{deal_id}/policy-evaluations")
@admits
def post_policy_evaluation(
    deal_id: UUID,
    body: PolicyEvaluateCreate,
    request: Request,
    user: Reader,
    session: Db,
) -> JSONResponse:
    user = require_roles("analyst")(user)
    del user
    _deal_or_404(session, deal_id)
    existing = session.scalar(
        select(Job).where(
            Job.deal_id == deal_id,
            Job.kind == "evaluate_policy",
            Job.status == "queued",
            Job.document_id.is_(None),
        )
    )
    if existing is not None:
        payload = existing.payload or {}
        if (
            payload.get("policy_code") == body.policy_code
            and payload.get("policy_version") == body.policy_version
        ):
            response = EnqueueOut(job=JobOut.model_validate(existing), idempotent_replay=True)
            return JSONResponse(status_code=200, content=response.model_dump(mode="json"))
        raise Conflict("a policy evaluation is already queued")
    job = enqueue_followup(
        session,
        deal_id=deal_id,
        document_id=None,
        kind="evaluate_policy",
        payload={"policy_code": body.policy_code, "policy_version": body.policy_version},
        settings=request.app.state.settings,
        now=utcnow(),
        request_id=request.state.request_id,
    )
    if job is None:
        raise Conflict("a policy evaluation is already queued")
    session.commit()
    response = EnqueueOut(job=JobOut.model_validate(job), idempotent_replay=False)
    return JSONResponse(status_code=202, content=response.model_dump(mode="json"))


@router.get("/v1/deals/{deal_id}/policy-checks", response_model=list[PolicyCheckOut])
def list_policy_checks(
    deal_id: UUID,
    user: Reader,
    session: Db,
    current_only: bool = True,
) -> list[PolicyCheck]:
    del user
    _deal_or_404(session, deal_id)
    query = select(PolicyCheck).where(PolicyCheck.deal_id == deal_id)
    if current_only:
        query = query.where(PolicyCheck.is_current.is_(True))
    return list(session.scalars(query.order_by(PolicyCheck.rule_code, PolicyCheck.created_at)).all())


@router.get("/v1/deals/{deal_id}/policy-runs")
def list_policy_runs(deal_id: UUID, user: Reader, session: Db) -> list[dict[str, object]]:
    del user
    _deal_or_404(session, deal_id)
    rows = session.scalars(
        select(PolicyRun).where(PolicyRun.deal_id == deal_id).order_by(PolicyRun.created_at)
    ).all()
    return [
        {
            "id": str(row.id),
            "policy_code": row.policy_code,
            "policy_version": row.policy_version,
            "input_fingerprint": row.input_fingerprint,
            "overall_status": row.overall_status,
            "overall_reason": row.overall_reason,
            "check_count": row.check_count,
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


@router.post("/v1/deals/{deal_id}/policy-checks/{check_id}/note", response_model=PolicyCheckOut)
def post_policy_note(
    deal_id: UUID,
    check_id: UUID,
    body: NoteCreate,
    request: Request,
    user: Commenter,
    session: Db,
) -> PolicyCheck:
    _deal_or_404(session, deal_id)
    check = note_policy_check(
        session,
        deal_id=deal_id,
        check_id=check_id,
        user=user,
        note=body.note,
        now=utcnow(),
        request_id=request.state.request_id,
    )
    session.commit()
    return check


@router.post("/v1/deals/{deal_id}/exceptions/{exception_id}/comments", status_code=201)
def post_comment(
    deal_id: UUID,
    exception_id: UUID,
    body: CommentCreate,
    request: Request,
    user: Commenter,
    session: Db,
) -> dict[str, str]:
    _deal_or_404(session, deal_id)
    comment = comment_on_exception(
        session,
        deal_id=deal_id,
        exception_id=exception_id,
        user=user,
        body=body.body,
        now=utcnow(),
        request_id=request.state.request_id,
    )
    session.commit()
    return {"id": str(comment.id), "exception_id": str(exception_id)}


@router.post("/v1/deals/{deal_id}/exceptions/{exception_id}/resolve", response_model=dict)
@admits
def post_resolve(
    deal_id: UUID,
    exception_id: UUID,
    body: ResolveCreate,
    request: Request,
    user: Resolver,
    session: Db,
) -> dict[str, str | None]:
    _deal_or_404(session, deal_id)
    exception = resolve_exception(
        session,
        deal_id=deal_id,
        exception_id=exception_id,
        user=user,
        rationale=body.rationale,
        field_id=body.field_id,
        settings=request.app.state.settings,
        now=utcnow(),
        request_id=request.state.request_id,
    )
    session.commit()
    return {
        "id": str(exception.id),
        "status": exception.status,
        "resolution_value": exception.resolution_value,
    }


@router.post("/v1/deals/{deal_id}/fields/{field_id}/corrections")
@admits
def post_correction(
    deal_id: UUID,
    field_id: UUID,
    body: CorrectionCreate,
    request: Request,
    user: Resolver,
    session: Db,
) -> JSONResponse:
    _deal_or_404(session, deal_id)
    numeric = None
    if body.value_numeric is not None:
        try:
            numeric = quantize(parse_number(body.value_numeric))
        except Exception as exc:
            raise BadRequest("value_numeric is not a number") from exc
    field = correct_field(
        session,
        deal_id=deal_id,
        field_id=field_id,
        user=user,
        reason=body.reason,
        value_numeric=numeric,
        value_text=body.value_text,
        settings=request.app.state.settings,
        now=utcnow(),
        request_id=request.state.request_id,
    )
    session.commit()
    return JSONResponse(
        status_code=201,
        content={
            "id": str(field.id),
            "supersedes_field_id": None
            if field.supersedes_field_id is None
            else str(field.supersedes_field_id),
            "value_numeric": None if field.value_numeric is None else format(field.value_numeric, "f"),
            "value_text": field.value_text,
            "is_current": field.is_current,
        },
    )


@router.get("/v1/deals/{deal_id}/exception-report")
def get_exception_report(deal_id: UUID, request: Request, user: Reader, session: Db) -> dict:
    del user
    _deal_or_404(session, deal_id)
    return exception_report(session, deal_id, request.app.state.settings.source_hierarchy)


@router.get("/v1/deals/{deal_id}/exception-report.csv")
def get_exception_report_csv(deal_id: UUID, request: Request, user: Reader, session: Db) -> Response:
    del user
    _deal_or_404(session, deal_id)
    report = exception_report(session, deal_id, request.app.state.settings.source_hierarchy)
    return Response(content=exception_report_csv(report), media_type="text/csv")


@router.get("/v1/deals/{deal_id}/audit-export")
def get_audit_export(deal_id: UUID, user: Reader, session: Db) -> dict:
    del user
    _deal_or_404(session, deal_id)
    return audit_export(session, deal_id)


@router.get("/v1/deals/{deal_id}/audit-export.csv")
def get_audit_export_csv(deal_id: UUID, user: Reader, session: Db) -> Response:
    del user
    _deal_or_404(session, deal_id)
    return Response(content=audit_export_csv(audit_export(session, deal_id)), media_type="text/csv")


@router.post("/v1/deals/{deal_id}/approvals", response_model=ApprovalOut, status_code=201)
@admits
def post_approval(
    deal_id: UUID,
    body: ApprovalCreate,
    request: Request,
    user: Reader,
    session: Db,
) -> Approval:
    deal = _deal_or_404(session, deal_id)
    if body.decision in {"draft", "in_review"}:
        user = require_roles("analyst", "reviewer", "approver")(user)
    approval = record_approval(
        session,
        deal=deal,
        user=user,
        decision=body.decision,
        comment=body.comment,
        now=utcnow(),
        request_id=request.state.request_id,
        settings=request.app.state.settings,
    )
    session.commit()
    return approval


@router.get("/v1/deals/{deal_id}/approvals", response_model=list[ApprovalOut])
def list_approvals(deal_id: UUID, user: Reader, session: Db) -> list[Approval]:
    del user
    _deal_or_404(session, deal_id)
    return list(
        session.scalars(
            select(Approval).where(Approval.deal_id == deal_id).order_by(Approval.created_at)
        ).all()
    )
