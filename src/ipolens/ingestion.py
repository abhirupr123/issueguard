"""Store a document once per (deal, sha256) and enqueue a single parse job.

Re-uploading the same bytes returns the existing document and does not enqueue
again. That includes a failed parse: uploading the file a second time is not
how an operator retries. Retry is an explicit action on the job, so the audit
log shows who asked for another attempt.

A new checksum is refused when the queue is already at MAX_PENDING_JOBS. The
refusal happens before the blob is written and before any row for that upload
is staged. The same checksum, already stored, is still a replay.
"""

import hashlib
import uuid
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ipolens.audit import record_audit
from ipolens.config import Settings
from ipolens.domain import NON_EVIDENCE_TYPES, rank_for
from ipolens.errors import Conflict
from ipolens.jobs import enqueue_parse_job, ensure_queue_room, latest_parse_job, lock_queue
from ipolens.models import Deal, Document, Job, User, utcnow
from ipolens.outbox import emit_outbox
from ipolens.storage import ObjectStore


@dataclass(frozen=True, slots=True)
class IngestResult:
    document: Document
    job: Job | None
    idempotent_replay: bool


def ingest_document(
    session: Session,
    *,
    deal: Deal,
    user: User,
    filename: str,
    data: bytes,
    document_type: str,
    content_type: str = "application/pdf",
    confidentiality: str,
    source_owner: str | None,
    source_retrieved_at: datetime | None,
    version_date: date | None,
    settings: Settings,
    store: ObjectStore,
    request_id: str | None,
) -> IngestResult:
    digest = hashlib.sha256(data).hexdigest()
    for _ in range(3):
        # The lock covers the checksum check and the insert. A replay does not
        # take a queue slot. A new file is refused before the blob is written
        # and before any document, job, or audit row is staged.
        lock_queue(session)
        existing = _by_checksum(session, deal.id, digest)
        if existing is not None:
            store.put(digest, data, content_type)
            return _replay(session, existing, user, filename, request_id)
        ensure_queue_room(session, settings)
        storage_uri = store.uri(digest)
        try:
            created = _create(
                session,
                deal=deal,
                user=user,
                filename=filename,
                digest=digest,
                storage_uri=storage_uri,
                byte_size=len(data),
                document_type=document_type,
                content_type=content_type,
                confidentiality=confidentiality,
                source_owner=source_owner,
                source_retrieved_at=source_retrieved_at,
                version_date=version_date,
                settings=settings,
                request_id=request_id,
            )
            store.put(digest, data, content_type)
            session.commit()
            return created
        except IntegrityError as exc:
            session.rollback()
            if getattr(exc.orig, "sqlstate", None) != "23505":
                raise
    existing = _by_checksum(session, deal.id, digest)
    if existing is not None:
        return _replay(session, existing, user, filename, request_id)
    raise Conflict("could not store the document")


def _by_checksum(session: Session, deal_id: uuid.UUID, digest: str) -> Document | None:
    return session.scalar(select(Document).where(Document.deal_id == deal_id, Document.sha256 == digest))


def _replay(
    session: Session,
    document: Document,
    user: User,
    attempted_filename: str,
    request_id: str | None,
) -> IngestResult:
    now = utcnow()
    record_audit(
        session,
        action="document.ingest.idempotent_replay",
        entity_type="document",
        entity_id=document.id,
        deal_id=document.deal_id,
        actor_type="user",
        actor_id=user.id,
        actor_role=user.role,
        after={
            "sha256": document.sha256,
            "attempted_filename": attempted_filename,
            "stored_filename": document.filename,
            "ingestion_status": document.ingestion_status,
        },
        reason="same checksum already stored for this deal",
        request_id=request_id,
        occurred_at=now,
    )
    session.commit()
    job = latest_parse_job(session, document.id)
    return IngestResult(document=document, job=job, idempotent_replay=True)


def _create(
    session: Session,
    *,
    deal: Deal,
    user: User,
    filename: str,
    digest: str,
    storage_uri: str,
    byte_size: int,
    document_type: str,
    content_type: str,
    confidentiality: str,
    source_owner: str | None,
    source_retrieved_at: datetime | None,
    version_date: date | None,
    settings: Settings,
    request_id: str | None,
) -> IngestResult:
    now = utcnow()
    current_max = session.scalar(
        select(func.max(Document.version)).where(
            Document.deal_id == deal.id,
            Document.document_type == document_type,
        )
    )
    version = int(current_max or 0) + 1
    previous = session.scalars(
        select(Document).where(
            Document.deal_id == deal.id,
            Document.document_type == document_type,
            Document.is_current.is_(True),
        )
    ).all()
    for old in previous:
        old.is_current = False
    session.flush()

    document = Document(
        deal_id=deal.id,
        document_type=document_type,
        filename=filename,
        content_type=content_type,
        sha256=digest,
        version=version,
        version_date=version_date,
        is_current=True,
        usable_as_evidence=document_type not in NON_EVIDENCE_TYPES,
        source_rank=rank_for(document_type, settings.source_hierarchy),
        confidentiality=confidentiality,
        source_owner=source_owner,
        source_retrieved_at=source_retrieved_at,
        storage_key=digest,
        storage_uri=storage_uri,
        byte_size=byte_size,
        ingestion_status="queued",
        created_by=user.id,
        created_at=now,
    )
    session.add(document)
    session.flush()
    for old in previous:
        old.superseded_by = document.id
        record_audit(
            session,
            action="document.superseded",
            entity_type="document",
            entity_id=old.id,
            deal_id=deal.id,
            actor_type="user",
            actor_id=user.id,
            actor_role=user.role,
            before={"is_current": True, "version": old.version},
            after={"is_current": False, "superseded_by": str(document.id), "version": old.version},
            request_id=request_id,
            occurred_at=now,
        )
    record_audit(
        session,
        action="document.created",
        entity_type="document",
        entity_id=document.id,
        deal_id=deal.id,
        actor_type="user",
        actor_id=user.id,
        actor_role=user.role,
        after={
            "document_type": document_type,
            "filename": filename,
            "sha256": digest,
            "version": version,
            "byte_size": byte_size,
            "ingestion_status": "queued",
            "usable_as_evidence": document.usable_as_evidence,
            "source_rank": document.source_rank,
            "confidentiality": confidentiality,
        },
        request_id=request_id,
        occurred_at=now,
    )
    job = enqueue_parse_job(
        session,
        document=document,
        user=user,
        settings=settings,
        now=now,
        request_id=request_id,
    )
    emit_outbox(
        session,
        aggregate_type="document",
        aggregate_id=document.id,
        event_type="document.ingested",
        payload={
            "deal_id": str(deal.id),
            "document_id": str(document.id),
            "document_type": document_type,
            "sha256": digest,
            "version": version,
            "filename": filename,
            "byte_size": byte_size,
        },
        idempotency_key=f"document.ingested:{document.id}",
        occurred_at=now,
    )
    return IngestResult(document=document, job=job, idempotent_replay=False)
