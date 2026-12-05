"""Append a row to audit_events. Callers commit.

The database trigger is what makes the table append-only. This module only
inserts, so application code has no update or delete helper to misuse.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from ipolens.logging_config import current_request_id
from ipolens.models import AuditEvent, utcnow


def record_audit(
    session: Session,
    *,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID,
    actor_type: str,
    actor_id: uuid.UUID | None = None,
    actor_role: str | None = None,
    deal_id: uuid.UUID | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    reason: str | None = None,
    request_id: str | None = None,
    occurred_at: datetime | None = None,
) -> AuditEvent:
    event = AuditEvent(
        occurred_at=occurred_at or utcnow(),
        actor_type=actor_type,
        actor_id=actor_id,
        actor_role=actor_role,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        deal_id=deal_id,
        before=before,
        after=after,
        reason=reason,
        request_id=request_id if request_id is not None else current_request_id(),
    )
    session.add(event)
    return event
