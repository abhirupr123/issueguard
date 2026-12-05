"""Deal (case) creation. Opening a case is not an investment decision."""

from sqlalchemy.orm import Session

from ipolens.audit import record_audit
from ipolens.models import Deal, User, utcnow


def create_deal(
    session: Session,
    *,
    user: User,
    name: str,
    issuer_name: str,
    issue_type: str,
    confidentiality: str,
    reference_code: str | None,
    request_id: str | None,
) -> Deal:
    now = utcnow()
    deal = Deal(
        name=name.strip(),
        issuer_name=issuer_name.strip(),
        issue_type=issue_type,
        status="open",
        confidentiality=confidentiality,
        reference_code=reference_code.strip() if reference_code else None,
        created_by=user.id,
        created_at=now,
        updated_at=now,
    )
    session.add(deal)
    session.flush()
    record_audit(
        session,
        action="deal.created",
        entity_type="deal",
        entity_id=deal.id,
        deal_id=deal.id,
        actor_type="user",
        actor_id=user.id,
        actor_role=user.role,
        after={
            "name": deal.name,
            "issuer_name": deal.issuer_name,
            "issue_type": deal.issue_type,
            "status": deal.status,
            "confidentiality": deal.confidentiality,
            "reference_code": deal.reference_code,
        },
        request_id=request_id,
        occurred_at=now,
    )
    session.commit()
    return deal
